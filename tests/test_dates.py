"""Date filter parameters are typed calendar dates, not free-form strings."""

from __future__ import annotations

import pytest

from teslamate_mcp.config import Settings
from teslamate_mcp.server import create_server

_DUMMY_DB_URL = "postgresql://teslamate:secret@example.test/teslamate"

# Every tool whose start_date/end_date filter compares against a local calendar day.
_DATE_FILTERS = {
    "search_drives": ("start_date", "end_date"),
    "search_charging_sessions": ("start_date", "end_date"),
    "get_charging_costs": ("start_date", "end_date"),
    "get_charging_cost_estimates": ("start_date", "end_date"),
    "get_timeline": ("start_date", "end_date"),
    "get_trips": ("start_date", "end_date"),
}


@pytest.mark.asyncio
async def test_date_filters_advertise_the_date_format() -> None:
    """Clients should see format=date, not just an untyped string."""
    mcp = create_server(Settings(database_url=_DUMMY_DB_URL))
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    for tool_name, params in _DATE_FILTERS.items():
        for param in params:
            prop = tools[tool_name].input_schema["properties"][param]
            assert {"type": "string", "format": "date"} in prop["anyOf"], (tool_name, param)


async def test_invalid_date_is_rejected_before_sql(mcp_session) -> None:
    """A malformed date is a client error, not a PostgreSQL syntax error."""
    async with mcp_session() as session:
        result = await session.call_tool("search_drives", {"start_date": "last week"})
    text = " ".join(getattr(content, "text", str(content)) for content in result.content)
    assert result.is_error
    assert "validation error" in text
    assert "invalid input syntax for type date" not in text
