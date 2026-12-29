"""Remove text for good: the one operation that changes committed events.

Events keep their ids, types and links, so cursors, receipts and tool pairs still line
up. Only what they say is gone.
"""

import json
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from .types import TurnClosed

MARK = "[已彻底删除]"
type Data = dict[str, Any]


class InUse(TurnClosed):
    """A reply still being written holds the text. Writing it down again would undo this."""


def variants(phrases: Iterable[str]) -> list[str]:
    """Each phrase as it reads in plain text and inside a JSON string, longest first."""
    found = set()
    for phrase in phrases:
        found.add(phrase)
        for ascii_only in (False, True):
            # A record quoted inside another event is escaped once more.
            once = json.dumps(phrase, ensure_ascii=ascii_only)[1:-1]
            found |= {once, json.dumps(once, ensure_ascii=ascii_only)[1:-1]}
    return sorted(filter(None, found), key=len, reverse=True)


def _without(value: object, phrases: Sequence[str]) -> object:
    if isinstance(value, str):
        for phrase in phrases:
            value = value.replace(phrase, MARK)
        return value
    if isinstance(value, list):
        return [_without(item, phrases) for item in value]
    if isinstance(value, dict):
        return {key: _without(item, phrases) for key, item in value.items()}
    return value


def _blocks(content: list[Data]) -> list[Data]:
    said = {"text": {"text": MARK}, "tool_use": {"input": {}}}
    return [block | said.get(block["type"], {"content": MARK}) for block in content]


def _blank(kind: str, data: Data) -> Data:
    """An event of a conversation being erased, with everything it says removed."""
    match kind:
        case "message.committed":
            return data | {"content": _blocks(data["content"])}
        case "tool.requested":
            return data | {"arguments": {}}
        case "tool.result" if data.get("result"):
            return data | {"result": data["result"] | {"content": MARK}}
        case "signal.received":
            return data | {"payload": _spoken(data["payload"])}
        case "interaction.requested":
            return data | {"prompt": _asked(data["prompt"])}
        case "interaction.resolved" if data.get("answer"):
            return data | {"answer": _spoken(data["answer"])}
        case "context.recalled":
            return data | {"text": MARK}
        case "context.compacted":
            return data | {
                "summary": MARK,
                "state": None,
                "quotes": [],
                "memory_ids": [],
            }
        case "reply.draft":
            return data | {"draft": _blank_text(data["draft"])}
        case "watch.triggered" | "notify.decided" | "notify.delivered":
            return data | {"summary": MARK}
    return data


def _blank_text(value: object) -> object:
    if isinstance(value, str):
        return MARK
    if isinstance(value, dict):
        return {key: _blank_text(item) for key, item in value.items()}
    return [_blank_text(item) for item in value] if isinstance(value, list) else value


def _spoken(payload: Data) -> Data:
    """A command or an answer keeps its shape and its ids, and loses its words."""
    out = dict(payload)
    for key in ("text", "quoted_context", "note"):
        if isinstance(out.get(key), str):
            out[key] = MARK
    if isinstance(out.get("answer"), dict):
        out["answer"] = _spoken(out["answer"])
    if isinstance(out.get("result"), dict):
        out["result"] = out["result"] | {"content": MARK}
    return out


def _asked(prompt: Data) -> Data:
    return prompt | {
        key: {} if key == "arguments" else MARK
        for key in ("arguments", "target", "note")
        if key in prompt
    }


def turns_of(db: sqlite3.Connection, events: Iterable[int]) -> set[str]:
    rows = db.execute(
        """SELECT DISTINCT turn FROM events WHERE turn IS NOT NULL
        AND id IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(events)),),
    )
    return {turn for (turn,) in rows}


def conversation(db: sqlite3.Connection, turns: Iterable[str]) -> list[Data]:
    """What was said in these turns, for the owner to look at before it goes."""
    rows = db.execute(
        """SELECT id,session,thread,turn,at,data FROM events WHERE type='message.committed'
        AND turn IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (json.dumps(sorted(turns)),),
    )
    out = []
    for row in rows:
        data = json.loads(row["data"])
        text = "\n".join(b["text"] for b in data["content"] if b["type"] == "text")
        if text.strip() and data.get("origin", "owner") in ("owner", None):
            keep = {k: row[k] for k in ("id", "session", "thread", "turn", "at")}
            out.append(keep | {"role": data["role"], "text": text})
    return out


def executions(db: sqlite3.Connection, turns: Iterable[str]) -> list[str]:
    rows = db.execute(
        "SELECT execution_id FROM tool_runs WHERE turn IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(turns)),),
    )
    return [key for (key,) in rows]


def erase(
    db: sqlite3.Connection,
    phrases: Sequence[str],
    turns: set[str],
    summarised: Callable[[Data], bool],
) -> int:
    """Blank whole turns and every other appearance of these phrases. Returns rows changed.

    `summarised` says whether a compaction could hold what is erased, beyond the
    ones that cover an erased turn.
    """
    words = variants(phrases)
    wanted = json.dumps(sorted(turns))
    # The last event of each erased turn, by thread: a later summary may cover it.
    ended = {
        (row["session"], row["thread"]): row["first"]
        for row in db.execute(
            """SELECT session,thread,min(id) AS first FROM events
            WHERE turn IN (SELECT value FROM json_each(?)) GROUP BY session,thread""",
            (wanted,),
        )
    }
    changed = 0
    holding = set(turns)
    for row in db.execute(
        """SELECT id,session,thread,turn,type,data FROM events
        WHERE turn IN (SELECT value FROM json_each(?)) OR type='context.compacted'
        OR EXISTS(SELECT 1 FROM json_each(?) word WHERE instr(data,word.value))
        ORDER BY id""",
        (wanted, json.dumps(words)),
    ).fetchall():
        whole = row["turn"] in turns
        summary = row["type"] == "context.compacted"
        data = json.loads(row["data"])
        first = ended.get((row["session"], row["thread"]))
        if (
            whole
            or summary
            and (
                summarised(data)
                or (first is not None and first <= data.get("through", 0))
            )
        ):
            data = _blank(row["type"], data)
        text = json.dumps(_without(data, words))
        if text != row["data"]:
            db.execute("UPDATE events SET data=? WHERE id=?", (text, row["id"]))
            changed += 1
            if row["turn"]:
                holding.add(row["turn"])
    for table, key, columns in (
        ("signals", "id", {"payload": _spoken}),
        (
            "tool_runs",
            "execution_id",
            {"arguments": lambda _: {}, "result": lambda r: r | {"content": MARK}},
        ),
        ("interactions", "id", {"prompt": _asked, "answer": _spoken}),
        ("turns", "id", {"wait": lambda w: w, "error": lambda e: e}),
    ):
        owner = "id" if table == "turns" else "turn"
        for row in db.execute(
            f"SELECT {key},{owner} AS owner,{','.join(columns)} FROM {table}"
        ).fetchall():
            for column, blank in columns.items():
                if row[column] is None:
                    continue
                data = json.loads(row[column])
                if row["owner"] in turns:
                    data = blank(data)
                text = json.dumps(_without(data, words))
                if text != row[column] and data is not None:
                    db.execute(
                        f"UPDATE {table} SET {column}=? WHERE {key}=?", (text, row[key])
                    )
                    changed += 1
                    if row["owner"]:
                        holding.add(row["owner"])
    if db.execute(
        """SELECT 1 FROM turns WHERE status IN ('QUEUED','RUNNING','WAITING')
        AND id IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(holding)),),
    ).fetchone():
        raise InUse
    return changed


def leftovers(db: sqlite3.Connection, phrases: Sequence[str]) -> list[str]:
    """The tables where one of these phrases can still be read."""
    words = variants(phrases)
    found = []
    for (table,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND sql NOT LIKE 'CREATE VIRTUAL%' ORDER BY name"
    ).fetchall():
        for row in db.execute(f'SELECT * FROM "{table}"'):
            texts = [
                v.decode("utf-8", "replace") if isinstance(v, bytes) else v
                for v in tuple(row)
                if isinstance(v, str | bytes)
            ]
            if any(word in text for word in words for text in texts):
                found.append(table)
                break
    return found
