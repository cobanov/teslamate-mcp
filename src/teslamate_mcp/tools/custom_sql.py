"""The `run_sql` tool: untrusted user SQL executed under PG-level guardrails."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from ..db import fetch_readonly

logger = logging.getLogger(__name__)

_FORBIDDEN_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|CREATE|ALTER|TRUNCATE|GRANT|REVOKE|"
    r"COPY|VACUUM|CLUSTER|REINDEX|REFRESH|CALL|DO|EXECUTE|LISTEN|NOTIFY|"
    r"LOCK|SECURITY|RESET|DISCARD|CHECKPOINT)\b",
    re.IGNORECASE,
)

# Opening delimiter of a dollar-quoted string: $$ or $tag$ (the tag follows
# unquoted-identifier rules, so a $1 parameter placeholder never matches).
_DOLLAR_QUOTE_OPEN = re.compile(r"\$[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*\$|\$\$")


class SqlValidationError(ValueError):
    """Raised when a user-supplied SQL query fails the cheap pre-check."""


def _strip_safe(sql: str) -> str:
    """Remove comments and string literals so keyword detection doesn't false-positive.

    A single left-to-right scan, so comment markers inside a literal (and
    quotes inside a comment) are not mistaken for the real thing. Handles
    the literal forms PostgreSQL accepts: plain '...' strings, E'...'
    escape strings, "..." quoted identifiers, and $tag$...$tag$
    dollar-quoted strings.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        pair = sql[i : i + 2]
        if pair == "--":
            while i < n and sql[i] not in "\r\n":
                i += 1
            out.append(" ")
        elif pair == "/*":
            # PostgreSQL block comments nest.
            depth, i = 1, i + 2
            while i < n and depth:
                if sql[i : i + 2] == "/*":
                    depth, i = depth + 1, i + 2
                elif sql[i : i + 2] == "*/":
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            out.append(" ")
        elif sql[i] in "'\"":
            quote = sql[i]
            # In an E'...' string a backslash escapes the next character,
            # so an escaped quote does not end the literal.
            escape_string = (
                quote == "'"
                and i > 0
                and sql[i - 1] in "eE"
                and (i == 1 or not (sql[i - 2].isalnum() or sql[i - 2] in "_$"))
            )
            i += 1
            while i < n:
                if escape_string and sql[i] == "\\":
                    i += 2
                elif sql[i] == quote:
                    if sql[i + 1 : i + 2] == quote:  # doubled quote = escaped
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
            out.append(quote * 2)
        elif sql[i].isalpha() or sql[i] == "_" or ord(sql[i]) >= 128:
            # PostgreSQL identifiers can contain dollar signs. Consume the
            # entire identifier before looking for a dollar-quote delimiter.
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in "_$" or ord(sql[i]) >= 128):
                i += 1
            out.append(sql[start:i])
        elif sql[i] == "$" and (match := _DOLLAR_QUOTE_OPEN.match(sql, i)):
            delimiter = match.group(0)
            end = sql.find(delimiter, match.end())
            i = n if end == -1 else end + len(delimiter)
            out.append("''")
        else:
            out.append(sql[i])
            i += 1
    return "".join(out)


def validate_sql(sql: str) -> None:
    """Cheap first-line defense. The PG read-only transaction is the real guarantee."""
    stripped = sql.strip()
    if not stripped:
        raise SqlValidationError("Query is empty")

    clean = _strip_safe(stripped).strip()
    if not clean:
        raise SqlValidationError("Query contains no executable statement")

    # Reject multi-statement queries. A trailing ';' is fine; ';' in the middle is not.
    body = clean.rstrip().rstrip(";")
    if ";" in body:
        raise SqlValidationError("Multiple SQL statements are not allowed")

    leading_word = re.match(r"\s*([A-Za-z]+)", body)
    if leading_word is None:
        raise SqlValidationError("Query must start with SELECT or WITH")
    first_keyword = leading_word.group(1).upper()
    if first_keyword not in {"SELECT", "WITH"}:
        raise SqlValidationError("Only SELECT or WITH ... SELECT queries are allowed")

    if _FORBIDDEN_KEYWORDS.search(body):
        raise SqlValidationError("Query contains a forbidden keyword")


def register_custom_sql(
    mcp: MCPServer,
    *,
    statement_timeout_ms: int,
    row_limit: int,
) -> None:
    """Register the `run_sql` tool on the given server."""

    annotations = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    )

    description = (
        "Execute a custom read-only SQL query against the TeslaMate database. "
        "Only SELECT (and WITH ... SELECT) statements are accepted. The query "
        "runs in a READ ONLY transaction with a statement timeout and returns at "
        f"most {row_limit} rows, whatever LIMIT it has: aggregate, or page with "
        "ORDER BY plus LIMIT/OFFSET, for more. Values are metric and timestamps "
        "UTC, as stored by TeslaMate. Call `get_database_schema` first to learn "
        "the available tables and columns."
    )

    async def run_sql(
        ctx: Context,
        query: str = Field(
            ...,
            description="A single SELECT or WITH...SELECT statement.",
            min_length=1,
        ),
    ) -> list[dict[str, Any]]:
        try:
            validate_sql(query)
        except SqlValidationError as exc:
            logger.warning("run_sql rejected query: %s", exc)
            raise
        pool = ctx.request_context.lifespan_context.pool

        logger.info(
            "run_sql executing %d-char query (timeout %dms)", len(query), statement_timeout_ms
        )
        start = time.perf_counter()
        rows = await fetch_readonly(pool, query, statement_timeout_ms, max_rows=row_limit)
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        logger.info("run_sql returned %d row(s) in %dms", len(rows), elapsed_ms)
        return rows

    run_sql.__annotations__["ctx"] = Context
    mcp.tool(name="run_sql", description=description, annotations=annotations)(run_sql)
