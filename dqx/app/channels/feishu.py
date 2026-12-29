import json
import os
import sqlite3
from dataclasses import dataclass, field
from typing import Any

import httpx

from dqx.runtime.crash import crashpoint
from dqx.runtime.events import emit, select
from dqx.runtime.interactions import get
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand

from .. import groups, outbox
from ..ag_ui import field as required

type Data = dict[str, Any]


WEB_ONLY = {"track_reply", "revise_reply"}


def card(data: Data) -> Data:
    prompt = data["prompt"]
    text = json.dumps(prompt, ensure_ascii=False)
    return {
        "header": {"title": {"tag": "plain_text", "content": "DQX · 操作审批"}},
        "elements": [
            {"tag": "div", "text": {"tag": "plain_text", "content": text}},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": label},
                        "value": {"interaction": data["id"], "decision": decision},
                    }
                    for label, decision in (("批准", "approve"), ("拒绝", "deny"))
                ],
            },
        ],
    }


@dataclass
class Feishu:
    store: SQLiteStore
    http: httpx.AsyncClient
    session: str
    chat: str = field(repr=False)
    owner: str = field(repr=False)
    app: str = field(repr=False)
    secret: str = field(repr=False)

    @classmethod
    def configured(cls, store: SQLiteStore, http: httpx.AsyncClient) -> "Feishu|None":
        if os.getenv("DQX_FEISHU_SESSION"):
            return cls(
                store,
                http,
                os.environ["DQX_FEISHU_SESSION"],
                os.environ["DQX_FEISHU_CHAT"],
                os.environ["DQX_FEISHU_OWNER"],
                os.environ["DQX_FEISHU_APP"],
                os.environ["DQX_FEISHU_SECRET"],
            )
        return None

    async def receive(self, runtime: Runtime, body: Data) -> Data:
        try:
            header, event = body["header"], body["event"]
            if header["app_id"] != self.app:
                raise PermissionError
            if header["event_type"] == "im.message.receive_v1":
                sender = event["sender"]
                message = event["message"]
                if (
                    sender["sender_type"] != "user"
                    or sender["sender_id"]["open_id"] != self.owner
                    or message["chat_type"] != "group"
                    or message["chat_id"] != self.chat
                ):
                    raise PermissionError
                if message["message_type"] != "text":
                    raise InvalidCommand
                text = required(json.loads(message["content"]), "text")
                accepted = await groups.post(
                    self.store, self.session, required(message, "message_id"), text
                )
                runtime.wake()
                return accepted
            if header["event_type"] == "card.action.trigger":
                if (
                    event["operator"]["open_id"] != self.owner
                    or event["context"]["open_chat_id"] != self.chat
                ):
                    raise PermissionError
                value = event["action"]["value"]
                if isinstance(value, str):
                    value = json.loads(value)
                key = required(value, "interaction")

                def allowed(db: sqlite3.Connection) -> bool:
                    item = get(db, key)
                    return (
                        item["kind"] == "approval"
                        and json.loads(item["prompt"]).get("name") not in WEB_ONLY
                        and select(
                            db, "turn.queued", session=self.session, turn=item["turn"]
                        ).fetchone()
                        is not None
                    )

                if not await self.store.transaction(allowed, read=True):
                    raise PermissionError
                return await runtime.respond(
                    key,
                    required(header, "event_id"),
                    {"decision": required(value, "decision")},
                )
        except (KeyError, TypeError, json.JSONDecodeError, AttributeError) as exc:
            raise InvalidCommand from exc
        raise InvalidCommand

    def discover(self, db: sqlite3.Connection) -> list[Data]:
        now = self.store.clock.now()
        # Rebuild the pending projection even if the process died after the source event.
        eligible = set()
        for event in select(
            db,
            "group.message",
            "interaction.requested",
            "notify.delivered",
            session=self.session,
        ):
            data = json.loads(event["data"])
            # A tracked reply is authorized for the private Web inbox only.
            # Its observation may quote the incoming message verbatim.
            if event["type"] == "notify.delivered" and str(
                data.get("source", "")
            ).startswith("reply:"):
                continue
            if event["type"] == "group.message" and data["speaker"] == "owner":
                continue
            if event["type"] == "interaction.requested" and (
                data["kind"] != "approval"
                or data["prompt"].get("name") in WEB_ONLY
                or get(db, data["id"])["status"] != "open"
            ):
                continue
            eligible.add(event["id"])
            key = f"feishu-{event['id']}"
            if not db.execute("SELECT 1 FROM outbox WHERE id=?", (key,)).fetchone():
                outbox.queue(db, self.session, key, "feishu", event["id"], now)
        return [
            r
            for r in outbox.pending(db, "feishu", now)
            if r["session"] == self.session and r["event"] in eligible
        ]

    async def send(self, token: str, key: str, data: Data) -> None:
        kind = "text"
        if "prompt" in data:
            kind = "interactive"
            content = card(data)
        elif "speaker" in data:
            content = {"text": f"[{data['speaker']}] {data['text']}"}
        else:
            content = {"text": data["summary"]}
        response = await self.http.post(
            "https://open.feishu.cn/open-apis/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            headers={"Authorization": "Bearer " + token},
            json={
                "receive_id": self.chat,
                "uuid": key,
                "msg_type": kind,
                "content": json.dumps(content, ensure_ascii=False),
            },
        )
        if response.raise_for_status().json().get("code") != 0:
            raise ValueError("Message not acknowledged")

    async def drain(self) -> int:
        rows = await self.store.transaction(self.discover)
        if not rows:
            return 0
        response = await self.http.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app, "app_secret": self.secret},
        )
        token = response.raise_for_status().json().get("tenant_access_token")
        if not token:
            raise ValueError("Bot unavailable")
        for row in rows:
            key = row["id"]
            await self.send(token, key, json.loads(row["data"]))
            crashpoint("feishu.sent")

            def commit(db: sqlite3.Connection, key: str = key) -> None:
                receipt = emit(
                    db,
                    self.session,
                    "main",
                    "channel.delivered",
                    {"id": key, "channel": "feishu"},
                    self.store.clock.now(),
                )
                db.execute("UPDATE outbox SET delivered=? WHERE id=?", (receipt, key))

            await self.store.transaction(commit)
        return len(rows)
