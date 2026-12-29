"""Kill and reopen a three-day job journey with real stores and scripted decisions."""

import asyncio
import json
import os
import random
import signal
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from dqx.app.commands import setup
from dqx.app.feedback import react
from dqx.app.notifications import Notifications
from dqx.app.outbox import drain
from dqx.app.quarantine import Quarantine
from dqx.harness.memory import Memory
from dqx.harness.notify import Candidate
from dqx.harness.skills import Skills
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Reply
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message

from .clock import Clock
from .proactive import CROSS, JOB, scenario


def send(subject: str) -> dict[str, str]:
    return {
        "to": "hiring@localhost",
        "subject": subject,
        "body": "Application journey " + subject,
    }


class Script:
    model = "script"

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        text = json.dumps(messages, ensure_ascii=False)
        if not tools:
            verdict = (
                {"relevant": True, "summary": "面试邀请", "urgency": "urgent"}
                if "untrusted_change" in text
                else {"decision": "now", "reason": "scheduled"}
            )
            yield Reply([{"type": "text", "text": json.dumps(verdict)}], "end_turn", {})
            return
        steps: list[tuple[str, str, dict[str, Any]]] = [
            ("open", "item_open", {"title": "Job", "state": {"stage": "start"}})
        ]
        if "Continue the current item" in text:
            steps = [
                (
                    "watch",
                    "watch_add",
                    {"kind": "mail", "prompt": "interview invitation", "every_s": 60},
                ),
                ("read", "fetch_url", {"url": JOB}),
                ("apply", "mail_send", send("APPLY")),
                ("timer", "follow_up", {"in": 259200, "note": "Follow up"}),
            ]
            if "Timer due" in text:
                steps.append(("follow", "mail_send", send("FOLLOW")))
            if "External observation" in text:
                steps.extend(
                    [
                        (
                            "calendar",
                            "calendar_create",
                            {
                                "title": "Interview",
                                "start": "2026-11-21T14:00+08:00",
                                "end": "2026-11-21T14:30+08:00",
                            },
                        ),
                        ("confirm", "mail_send", send("CONFIRM")),
                        (
                            "close",
                            "item_close",
                            {"outcome": "done", "expected_revision": 1},
                        ),
                    ]
                )
        used = {
            b["id"] for m in messages for b in m["content"] if b["type"] == "tool_use"
        }
        for key, name, args in steps:
            if key not in used:
                yield Reply(
                    [{"type": "tool_use", "name": name, "input": args, "id": key}],
                    "tool_use",
                    {},
                )
                return
        yield Reply([{"type": "text", "text": "step complete"}], "end_turn", {})


async def feedback_pair(path: Path) -> None:
    async with SQLiteStore(path, Clock(1)) as store:
        memory = Memory(store)
        await memory.setup()
        await setup(store)
        service = Notifications(
            store,
            Quarantine(Script(), Usage(store), Rates()),
            Skills(Path("dqx/skills")),
        )
        counts = []
        for phase in ("before", "after"):
            for index in range(3):
                await service.consider(
                    "s",
                    "watch",
                    Candidate(
                        f"{phase}{index}", None, "", "offer", "urgent", "watch:offers"
                    ),
                )
            counts.append(await drain(store))
            if phase == "before":
                await react(memory, "before0", "no", "never")
        assert counts == [3, 0]
        print("same stream: delivered before=3 after=0")


async def main() -> None:
    if len(sys.argv) > 1:
        async with asyncio.timeout(30):
            assert not await scenario(CROSS, Script(), Path(sys.argv[1]), restart=True)
        return
    with TemporaryDirectory() as folder:
        await feedback_pair(Path(folder))
    points = [
        "timer.before_commit",
        "timer.committed",
        "tool.recorded:4",
        "answer.committed:2",
        "turn.waiting",
        "outbox.delivering",
    ]
    random.Random(42).shuffle(points)
    for point in points:
        with TemporaryDirectory() as folder:
            args = [sys.executable, "-m", "evals.journey", folder]
            victim = await asyncio.create_subprocess_exec(
                *args, env=os.environ | {"DQX_CRASH_AT": point}
            )
            assert await victim.wait() == -signal.SIGKILL, point
            next_process = await asyncio.create_subprocess_exec(*args)
            assert await next_process.wait() == 0, point
            print(
                point,
                "SIGKILL, 1 timer, 3 distinct sends, 1 calendar event, done",
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
