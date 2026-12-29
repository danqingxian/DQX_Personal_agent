"""Exercise a running instance with one paid turn in an isolated session."""

import asyncio
import json
import os
from uuid import uuid4

import httpx

from dqx.runtime.types import Message


async def read_reply(
    http: httpx.AsyncClient, path: str, turn: str
) -> tuple[int, list[Message]]:
    cursor = 0
    messages: list[Message] = []
    async with http.stream(
        "GET", path + "/events?after=0", headers={"Accept": "text/event-stream"}
    ) as response:
        response.raise_for_status()
        frame_id = None
        async for line in response.aiter_lines():
            if line.startswith("id:"):
                frame_id = int(line[3:])
            elif line.startswith("data:") and frame_id is not None:
                event = json.loads(line[5:])
                if (
                    event["turn"] != turn
                    or frame_id != event["id"]
                    or frame_id <= cursor
                ):
                    raise SystemExit("smoke FAIL: inconsistent event stream")
                cursor, frame_id = frame_id, None
                if event["type"] == "message.committed":
                    messages.append(
                        {"id": cursor, "thread": "main", "turn": turn, **event["data"]}
                    )
                elif event["type"] == "turn.failed":
                    raise SystemExit("smoke FAIL: turn failed")
                elif event["type"] == "turn.succeeded":
                    return cursor, messages
    raise SystemExit("smoke FAIL: stream ended early")


async def main() -> None:
    path = f"/api/sessions/smoke-{uuid4().hex}"
    body = {"request_id": str(uuid4()), "input": "Reply only DQX_OK"}
    async with (
        asyncio.timeout(90),
        httpx.AsyncClient(
            base_url=os.environ["DQX_URL"],
            headers={"Authorization": "Bearer " + os.environ["DQX_TOKEN"]},
            timeout=30,
            trust_env=False,
        ) as http,
    ):
        submit = path + "/threads/main/turns"
        first = await http.post(submit, json=body)
        if first.status_code != 201:
            raise SystemExit(f"smoke FAIL: submit HTTP {first.status_code}")
        turn = first.json()["turn"]["id"]
        retry = await http.post(submit, json=body)
        if retry.status_code != 200 or retry.json()["turn"]["id"] != turn:
            raise SystemExit("smoke FAIL: duplicate submission")
        cursor, messages = await read_reply(http, path, turn)
        snapshot = (await http.get(path + "/snapshot")).raise_for_status().json()
        if (
            snapshot["cursor"] != cursor
            or snapshot["messages"] != messages
            or snapshot["turns"]
        ):
            raise SystemExit("smoke FAIL: snapshot mismatch")
        if [m["role"] for m in messages] != ["user", "assistant"] or "".join(
            block["text"] for block in messages[1]["content"]
        ).strip() != "DQX_OK":
            raise SystemExit("smoke FAIL: unexpected reply")
    print("smoke PASS: 201/200, one turn, one DQX_OK, SSE and snapshot agree")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        TypeError,
        LookupError,
    ) as error:
        # A transport traceback may include private URLs or response content.
        raise SystemExit(f"smoke FAIL: {type(error).__name__}") from None
