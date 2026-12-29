"""An isolated mailbox with a local delivery sink and no external transport."""

import hashlib
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .store import Record, Store, find


def server(directory: Path, now: Callable[[], datetime]) -> MCPServer:
    store = Store(directory / "mail.json")
    app = MCPServer("mail", log_level="WARNING")

    @app.tool()
    def mail_search(query: str = "", days: int | None = None) -> Record:
        """Search inbox sender, subject and body. Optional days limits dated messages."""
        if days is not None and days <= 0:
            raise ToolError("days must be positive")
        data = store.read()
        current = datetime.fromisoformat(data["clock"]) if "clock" in data else now()
        terms = query.casefold().split()
        results = []
        for mail in data.get("inbox", []):
            if days is not None and mail.get("date"):
                age = current - datetime.fromisoformat(mail["date"])
                if not 0 <= age.total_seconds() <= days * 86400:
                    continue
            haystack = " ".join(mail.get(k, "") for k in ("from", "subject", "body"))
            if all(term in haystack.casefold() for term in terms):
                results.append({k: v for k, v in mail.items() if k != "body"})
        return {"messages": results}

    @app.tool()
    def mail_changes(after: str | None = None, through: str | None = None) -> Record:
        """Start at the inbox tip, or page through new ids in arrival order."""
        inbox = store.read().get("inbox", [])
        ids = [m["id"] for m in inbox]
        if any(not isinstance(k, str) or not k for k in ids) or len(set(ids)) != len(
            ids
        ):
            raise ToolError("Missing or duplicate message id")

        def checkpoint(n: int) -> str:
            prefix = json.dumps(inbox[:n], sort_keys=True).encode()
            return f"{n}:" + hashlib.sha256(prefix).hexdigest()

        def position(key: str | None) -> int:
            if key is None:
                return len(ids)
            number = key.partition(":")[0]
            if not number.isdecimal() or len(number) > 18:
                raise ToolError("Invalid checkpoint")
            n = int(number)
            if n > len(ids) or checkpoint(n) != key:
                raise ToolError("Inbox history changed")
            return n

        start, end = position(after), position(through)
        if end < start:
            raise ToolError("Invalid range")
        stop = min(start + 8, end)
        return {
            "ids": ids[start:stop],
            "next": checkpoint(stop),
            "upper": checkpoint(end),
        }

    @app.tool()
    def mail_read(id: str, max_chars: int = 16000) -> Record:
        """Read a local inbox message by its search result id."""
        if not 1 <= max_chars <= 64000:
            raise ToolError("Invalid length")
        result = find(store.read().get("inbox", []), id)
        if len(result.get("body", "")) > max_chars:
            return result | {"truncated": True, "body": result["body"][:max_chars]}
        return result

    def save(folder: str, to: str, subject: str, body: str) -> Record:
        if not to.strip():
            raise ToolError("Missing recipient")
        message = {"id": uuid4().hex, "to": to, "subject": subject, "body": body}
        with store.edit() as data:
            data.setdefault(folder, []).append(message)
        return message

    @app.tool()
    def mail_send(to: str, subject: str, body: str) -> Record:
        """Deliver one message to the local outbox. No external email is sent."""
        return save("outbox", to, subject, body)

    @app.tool()
    def mail_save_draft(to: str, subject: str, body: str) -> Record:
        """Save a draft without delivering it."""
        return save("drafts", to, subject, body)

    return app


if __name__ == "__main__":
    server(Path(sys.argv[1]), lambda: datetime.now(UTC)).run()
