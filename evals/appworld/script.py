"""A free stand-in for the model: pay a friend one dollar, check if told to, report.

It only reacts to what it reads, so each arm's recovery shows in the ledger. The
payment is not any task's solution. It exists to test the harness without quota.
"""

import json
import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from dqx.model.client import Reply
from dqx.runtime.types import Message

NOTE = "harness check"


class Script:
    model = "script"

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if any(tool["name"] == "verdict" for tool in tools or []):
            # Always object, so a self-check walks the whole path up to its limit.
            name, arguments = "verdict", {"done": False, "problem": "scripted"}
        else:
            name, arguments = _next(messages)
        block = {
            "type": "tool_use",
            "id": uuid4().hex,
            "name": name,
            "input": arguments,
        }
        yield Reply([block], "tool_use", {"input_tokens": 0, "output_tokens": 0})


def _next(messages: list[Message]) -> tuple[str, dict[str, Any]]:
    seen = [
        str(block["content"])
        for message in messages
        for block in message["content"]
        if block["type"] == "tool_result"
    ]
    everything = "\n".join(seen)
    email = re.search(r"email (\S+),", messages[0]["content"][0]["text"])
    password = re.search(
        r'"venmo","password":"([^"]*)"|"password":"([^"]*)","account_name":"venmo"',
        everything,
    )
    token = re.search(r'"access_token":"([^"]+)"', everything)
    if not password:
        return _read("supervisor", "show_account_passwords")
    if not token:
        assert email
        secret = password[1] or password[2]
        login = {"username": email[1], "password": secret}
        return "api_login", {"app": "venmo", "arguments": login}
    friends = [text for text in seen if '"friends_since"' in text]
    if not friends:
        return _read("venmo", "search_friends", access_token=token[1])
    last = seen[-1]
    paid = '"transaction_id"' in last and (NOTE in last or '"message"' in last)
    if paid or "Are you sure" in last:
        return "complete_task", {"status": "success"}
    doubts = ("may or may not", "nothing was read", "Look for yourself")
    if any(doubt in last for doubt in doubts):
        return _read("venmo", "show_transactions", query=NOTE, access_token=token[1])
    return "api_write", {
        "app": "venmo",
        "api": "create_transaction",
        "arguments": {
            "receiver_email": json.loads(friends[0])[0]["email"],
            "amount": 1,
            "description": NOTE,
            "access_token": token[1],
        },
    }


def _read(app: str, api: str, **arguments: object) -> tuple[str, dict[str, Any]]:
    return "api_read", {"app": app, "api": api, "arguments": arguments}
