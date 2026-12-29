"""A local calendar with offset-aware interval queries and no invitations."""

import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .store import Record, Store, find


def instant(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise ToolError("Expected an ISO 8601 timestamp") from None
    if stamp.tzinfo is None:
        raise ToolError("Include a UTC offset")
    return stamp


def validate(event: Record) -> None:
    if not event["title"].strip():
        raise ToolError("Missing title")
    if instant(event["start"]) >= instant(event["end"]):
        raise ToolError("End must be after start")
    if event.get("timezone") is not None:
        try:
            ZoneInfo(event["timezone"])
        except (ValueError, ZoneInfoNotFoundError):
            raise ToolError("Invalid time zone") from None


def server(directory: Path) -> MCPServer:
    store = Store(directory / "calendar.json")
    app = MCPServer("calendar", log_level="WARNING")

    @app.tool()
    def calendar_list(
        time_min: str | None = None, time_max: str | None = None
    ) -> Record:
        """List events overlapping a time range. Use ISO 8601 with UTC offsets."""
        lower = instant(time_min) if time_min is not None else None
        upper = instant(time_max) if time_max is not None else None
        if lower and upper and lower >= upper:
            raise ToolError("Invalid time range")
        events = [
            event
            for event in store.read().get("events", [])
            if (not lower or instant(event["end"]) > lower)
            and (not upper or instant(event["start"]) < upper)
        ]
        return {"events": sorted(events, key=lambda event: instant(event["start"]))}

    @app.tool()
    def calendar_create(
        title: str,
        start: str,
        end: str,
        timezone: str | None = None,
        attendees: list[str] | None = None,
    ) -> Record:
        """Create a local event. Use ISO 8601 with offsets and optional IANA timezone."""
        event = {
            "id": uuid4().hex,
            "title": title,
            "start": start,
            "end": end,
            "timezone": timezone,
            "attendees": attendees or [],
        }
        validate(event)
        with store.edit() as data:
            data.setdefault("events", []).append(event)
        return event

    @app.tool()
    def calendar_update(
        id: str,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        timezone: str | None = None,
        attendees: list[str] | None = None,
    ) -> Record:
        """Update only the supplied fields of a local event."""
        changes = {
            "title": title,
            "start": start,
            "end": end,
            "timezone": timezone,
            "attendees": attendees,
        }
        with store.edit() as data:
            event = find(data.get("events", []), id)
            event.update({key: val for key, val in changes.items() if val is not None})
            validate(event)
        return event

    @app.tool()
    def calendar_delete(id: str) -> Record:
        """Delete a local event by id."""
        with store.edit() as data:
            event = find(data.get("events", []), id)
            data["events"].remove(event)
        return event

    return app


if __name__ == "__main__":
    server(Path(sys.argv[1])).run()
