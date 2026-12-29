"""One approved question about future mail and its conditional follow-up."""

import json
import sqlite3
from datetime import datetime
from email.errors import MessageError
from email.headerregistry import Address
from typing import Any
from uuid import uuid4

from dqx.runtime.events import append, emit, select
from dqx.runtime.store import enqueue, has_open_turn
from dqx.runtime.types import (
    InvalidCommand,
    ResourceMissing,
    Run,
    ToolCall,
    ToolOutcome,
    ToolWrite,
    Turn,
)

from . import bots, items
from .commands import deadline, definition
from .feedback import reactions
from .inbox import Cursor
from .outbox import deliver

type Data = dict[str, Any]

WHEN = {"deadline": "string", "weekday": "integer"}
MODES = ("first", "each")
ACTIONS = ("pause", "resume", "stop", "reschedule")
TIMING = "Use ISO local time with offset, e.g. 2027-02-12T15:00:00+08:00. For a named weekday provide weekday (Monday=1, Sunday=7)."
DEFINITIONS = [
    # No powers given: reply_rule (dqx/harness/context.py) alone says when to use these.
    # They come with a mailbox, whose own tools have not said what they can do either.
    definition(
        "track_reply",
        "Start one approved INBOX watch in main. Use directly after applying, submitting or writing when the owner wants to wait for a reply until a deadline. "
        "Prompt = matching criteria including identity, actionable replies and what to ignore. mode each notifies every matching message until the deadline; first stops on first match. "
        "If still no match after checking at deadline: remind and optionally save the exact approved draft (all three draft fields, only if requested; never sends). "
        "One call alone replaces item_open, watch_add, follow_up and draft calls. No website or prior mail lookup. "
        + TIMING,
        {
            "title": "string",
            "prompt": "string",
            **WHEN,
            "mode": MODES,
            "every_s": "integer",
            "draft_to": "string",
            "draft_subject": "string",
            "draft_body": "string",
        },
        "title",
        "prompt",
        "deadline",
    ),
    definition(
        "revise_reply",
        "Change an existing tracked reply at its recorded revision. action: pause, resume, stop or reschedule. Only reschedule takes a new deadline. "
        + TIMING,
        {"item": "string", "expected_revision": "integer", "action": ACTIONS, **WHEN},
        "item",
        "expected_revision",
        "action",
    ),
]


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def state(args: Data, now: float) -> Data:
    if not _text(args.get("title"), 160) or not _text(args.get("prompt"), 2400):
        raise InvalidCommand
    if args.keys() - DEFINITIONS[0]["input_schema"]["properties"].keys():
        raise InvalidCommand
    deadline(args, now)
    if args.get("mode", "first") not in MODES:
        raise InvalidCommand
    data = {
        "mode": args.get("mode", "first"),
        "kind": "reply",
        "stage": "等回信",
        "deadline": args["deadline"],
        "prompt": args["prompt"],
    }
    keys = ("to", "subject", "body")
    draft = {k: args.get("draft_" + k) for k in keys}
    if any("draft_" + k in args for k in keys):
        if not all(
            _text(draft[k], limit)
            for k, limit in zip(keys, (320, 512, 12000), strict=True)
        ):
            raise InvalidCommand
        if any(c in args["draft_" + k] for k in ("to", "subject") for c in "\r\n\x00"):
            raise InvalidCommand
        try:
            addr = Address(addr_spec=args["draft_to"])
        except (ValueError, MessageError) as exc:
            raise InvalidCommand from exc
        if not addr.domain or not addr.username:
            raise InvalidCommand
        data["draft"] = draft
    return data


def revise(call: ToolCall) -> ToolWrite:
    def apply(db: sqlite3.Connection, turn: Turn) -> ToolOutcome:
        args = call.arguments
        action = args.get("action")
        try:
            if not isinstance(args.get("item"), str) or action not in ACTIONS:
                raise InvalidCommand
            fields = {"item", "action", "expected_revision"}
            if action == "reschedule":
                fields.update(WHEN)
            if args.keys() - fields:
                raise InvalidCommand
            item = items.get(db, args["item"])
            if (
                item["session"] != turn.session
                or turn.thread not in ("main", item["thread"])
                or item["state"].get("kind") != "reply"
            ):
                raise InvalidCommand
            if action == "stop":
                action, args = "close", args | {"outcome": "dropped"}
            updated = items.change(db, item, action, args, turn.updated_at)
        except items.Conflict:
            return ToolOutcome(
                "This item changed. Ask the owner to review the latest revision.", True
            )
        except (InvalidCommand, ResourceMissing):
            return ToolOutcome(
                "Check item, action and future deadline with UTC offset and matching weekday.",
                True,
            )
        append(db, turn, "item.updated", updated)
        status = {"open": "正在检查", "paused": "已暂停", "dropped": "已停止"}[
            updated["status"]
        ]
        return ToolOutcome(
            f"委托已更新，当前{status}。约定截止时间 {updated['state']['deadline']}。"
        )

    return ToolWrite(write=apply)


def _notice(
    db: sqlite3.Connection, item: Data, now: float, key: str, text: str
) -> None:
    session = item["session"]
    data = {
        "id": f"reply:{item['id']}:{key}",
        "title": item["title"],
        "item": item["id"],
        "source": "reply:" + item["id"],
        "summary": text,
    }
    muted = bool(
        select(db, "notify.feedback", session=session).fetchone()
    ) and "never" in reactions(db, session, data["source"])
    # The Web inbox *is* the event log. Commit the requested notice with the
    # outcome. A transport copying this event is responsible for its own receipt.
    emit(
        db,
        session,
        item["thread"],
        "notify.decided",
        data
        | {
            "decision": "drop" if muted else "now",
            "reason": "主人要求不再推送" if muted else "按已批准的回信委托提醒",
            "context": {},
            "urgency": "normal",
        },
        now,
    )
    if not muted:
        deliver(db, session, data, now)


def conclude(
    db: sqlite3.Connection,
    item: Data,
    cursor: Cursor,
    now: float,
    matches: list[Data],
) -> bool:
    """Close only on a positive or a fully observed sample taken after the deadline."""
    data = item["state"]
    due = datetime.fromisoformat(data["deadline"]).timestamp()
    complete = cursor.through is not None and cursor.through >= due
    each = data.get("mode", "first") == "each"
    if each:
        for event in matches:
            status = (
                "本次检查已结束。"
                if complete
                else "这封回信已取消到期草稿。"
                if data.get("draft") and cursor.matches == 1
                else ""
            )
            _notice(
                db,
                item,
                now,
                "match-" + str(event["id"]),
                f"收到符合条件的邮件（{event['id']}）。{event['summary'][:1200]}\n{status}没有代你回复。",
            )
    if not complete and (each or not matches):
        if now >= due and cursor.warned != due and (cursor.source_error or cursor.gaps):
            cursor.warned = due
            _notice(
                db,
                item,
                now,
                "gap-" + str(item["revision"]),
                "到期了，仍有邮件没核对完。暂不存草稿，我会继续检查。你也可以先打开收件箱核实。",
            )
        return False
    data.update(cursor.receipt())
    text = ""
    if each and cursor.matches:
        data.update(
            outcome="matched", stage=f"检查结束，收到 {cursor.matches} 封相关回信"
        )
    elif matches:
        mid, summary = matches[0]["id"], matches[0]["summary"][:1200]
        data.update(outcome="matched", stage="收到回信", mail_id=mid, summary=summary)
        text = f"收到符合条件的邮件（{mid}）。{summary}\n已结束等待，没有代你回复。"
    else:
        data.update(outcome="elapsed", stage="已到期提醒")
        text = f"已到约定时间。检查了启用后的 {cursor.checked} 封新邮件，未识别到符合条件的回信。"
        if draft := data.get("draft"):
            data["stage"] = "正在存草稿"
            text += " 已安排保存预批草稿。请查看事项里的保存结果。没有发送邮件。"
            thread = item["thread"]
            # The owner can leave a question or an unapproved change open
            # on this thread. It must not block the already approved deadline.
            if has_open_turn(db, item["session"], thread):
                thread = bots.bind(
                    db, item["session"], uuid4().hex, item["bot"], now, "child", thread
                )["id"]
            turn, _ = enqueue(
                db,
                item["session"],
                thread,
                "draft:" + item["id"],
                "保存已核准的跟进草稿，不发送。",
                now,
                origin="item",
            )
            append(db, turn, "reply.draft", {"item": item["id"], "draft": draft})
    updated = items.unpack(
        db.execute(
            "UPDATE items SET status='done',state=?,revision=revision+1,updated_at=? WHERE id=? RETURNING *",
            (json.dumps(data), now, item["id"]),
        ).fetchone()
    )
    emit(db, item["session"], item["thread"], "item.updated", updated, now)
    if text:
        _notice(db, updated, now, "result", text)
    return True


def may_save(db: sqlite3.Connection, turn: str) -> bool:
    # The queued definition caps authority. A future draft also needs a
    # current grant at dispatch, including a retry after reconciliation.
    row = select(db, "reply.draft", turn=turn).fetchone()
    if not row:
        return True
    item = items.get(db, json.loads(row["data"])["item"])
    current = bots.definitions(db).get(item["bot"])
    return bool(current and {"track_reply", "mail_save_draft"} <= set(current["tools"]))


async def save(run: Run, draft: Data) -> None:
    """Execute the already approved text via the ordinary intent/recovery path."""
    if not any(
        e.turn == run.turn.id and e.type == "tool.requested" for e in run.history()
    ):
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "id": "draft",
                    "name": "mail_save_draft",
                    "input": draft,
                }
            ]
        )
    while not run.finished:
        await run.settle()
        if run.finished:
            return
        await run.inbox()
        result = next(
            (
                e
                for e in run.history()
                if e.turn == run.turn.id and e.type == "tool.result"
            ),
            None,
        )
        if not result:
            # An owner message cannot substitute for a reconciliation answer.
            text = "请在核实卡上确认这份草稿是否已保存。"
        else:
            text = (
                "草稿已保存，未发送。"
                if result.data["state"] == "SUCCEEDED"
                else "草稿未保存，没有发送。"
            )
        await run.reply([{"type": "text", "text": text}])


def observe(db: sqlite3.Connection, turn: Turn, kind: str, data: Data) -> None:
    if kind not in {"tool.result", "tool.unknown", "turn.failed", "turn.cancelled"}:
        return
    request = select(db, "reply.draft", turn=turn.id).fetchone()
    if not request:
        return
    item = items.get(db, json.loads(request["data"])["item"])
    state = item["state"]
    if kind in {"turn.failed", "turn.cancelled"}:
        if select(db, "tool.result", "tool.unknown", turn=turn.id).fetchone():
            return
        stage = "草稿任务已中止，请核实"
    elif kind == "tool.unknown":
        stage = "草稿结果待核实"
    else:
        stage = "已存草稿，未发送" if data["state"] == "SUCCEEDED" else "未能保存草稿"
    state["stage"] = stage
    updated = items.unpack(
        db.execute(
            "UPDATE items SET state=?,revision=revision+1,updated_at=? WHERE id=? RETURNING *",
            (json.dumps(state), turn.updated_at, item["id"]),
        ).fetchone()
    )
    emit(db, turn.session, item["thread"], "item.updated", updated, turn.updated_at)
    if stage == "未能保存草稿":
        _notice(
            db,
            updated,
            turn.updated_at,
            "draft-failed",
            "草稿没有保存成功，正文仍可在事项中查看。未发送。",
        )
