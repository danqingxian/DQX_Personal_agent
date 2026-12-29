"""A local, model-free watch on one literal line of an owner-selected source."""

import re
import sqlite3
from decimal import Decimal
from uuid import uuid4

from . import records as rec
from .compose import Data, InvalidPage, string

# Ignore clock times, dates, station IDs (S24) and Excel coordinates (B12).
# If a number is moved to a new column or its units change, stop comparing.
_TOKEN = re.compile(
    r"(?<![a-zA-Z0-9.:/+\-])[-+]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
    r"(?:\.[0-9]+)?(?![0-9.:/\-]|[eE][0-9+\-])"
)
_LIMIT = re.compile(r"[-+]?[0-9]{1,15}(?:\.[0-9]{1,10})?")
_NUMERIC = {"lte", "gte"}


def _rule(raw: object) -> Data:
    if not isinstance(raw, dict) or raw.get("kind") not in (
        "appears",
        "change",
        "gte",
        "lte",
    ):
        raise InvalidPage("请先选提醒条件。")
    needle = string(raw.get("needle"), 140)
    if "\n" in needle or "\r" in needle:
        raise InvalidPage("请在同一行里选几个字。")
    number = raw.get("number", 0)
    if type(number) is not int or not 0 <= number < 100:
        raise InvalidPage("请选择这一行里的一个数字。")
    return {
        "needle": needle,
        "kind": raw["kind"],
        "number": number,
        "threshold": string(raw.get("threshold", ""), 28, blank=True),
    }


def _extract(source: Data, rule: Data) -> Data:
    # Keep exact case and punctuation. The preview uses this same matching rule.
    needle = rule["needle"]
    hits = [s.strip() for s in source["text"].splitlines() if needle in s]
    line = hits[0] if hits else ""
    tail = line.partition(needle)[2]
    tokens = [m.group().replace(",", "") for m in _TOKEN.finditer(tail)]
    shape = line.partition(needle)[0] + needle + _TOKEN.sub("§", tail)
    return {
        "line": line[:720],
        "count": len(hits),
        "numbers": tokens[:100],
        "shape": shape,
        "long": len(line) > 720,
        "truncated": source["truncated"],
    }


def _evaluate(rule: Data, found: Data, at: float, previous: Data | None = None) -> Data:
    first = previous is None
    last = previous or {}
    kind = rule["kind"]
    count = found["count"]
    line = found["line"]
    value = None
    state = "normal"
    if count == 0:
        if found["truncated"]:
            raise InvalidPage("资料只读到前半段，无法判断这一行是否还在。")
        if first and kind != "appears":
            raise InvalidPage("没找到这一行，换几个原文里的字试试。")
        state = "missing"
    elif kind == "appears":
        state = "match"
    elif count != 1:
        if first:
            raise InvalidPage("有多行包含这些字。再多选几个字，直到只剩一行。")
        state = "ambiguous"
        line = ""
    elif found["long"] or (
        kind in _NUMERIC and found["shape"] != rule.get("shape", found["shape"])
    ):
        if first:
            raise InvalidPage("这一行超过 720 字，换一份按行排好的资料。")
        state = "different"
    elif kind in _NUMERIC:
        n = rule["number"]
        if n >= len(found["numbers"]):
            raise InvalidPage(
                "没找到这个数。把关键词留在数字左边，避开日期、时间和编号。"
            )
        value = found["numbers"][n]
        if not _LIMIT.fullmatch(value) or not _LIMIT.fullmatch(rule["threshold"]):
            raise InvalidPage("请选择读数，填入一个十进制数，不带单位。")
        number, target = Decimal(value), Decimal(rule["threshold"])
        if number <= target if kind == "lte" else number >= target:
            state = "match"

    alert = False
    if state == "ambiguous":
        summary = "多行匹配，请检查原文"
        alert = True
    elif state == "different":
        summary = "行格式或单位变了，已暂停比较"
        alert = True
    elif state == "missing":
        summary = "还没出现" if kind == "appears" else "这一行不见了"
        alert = kind != "appears"
    elif kind == "appears":
        summary = "已出现 · " + line[:90]
        alert = True
    elif kind == "change":
        summary = line[:120]
        alert = True
    else:
        prior = last.get("value")
        summary = (str(prior) + " → " if prior is not None else "") + str(value)
        if state == "match":
            summary += " · 已符合条件"
            alert = last.get("state") != "match"
    return {
        "at": at,
        "line": line,
        "state": state,
        "value": value,
        "alert": bool(alert and not first),
        "headline": summary,
        "edition": last.get("edition", 0) + 1,
    }


def _different(kind: str, old: Data, new: Data) -> bool:
    if old["state"] != new["state"]:
        return True
    if kind in _NUMERIC:
        return (
            new["value"] is not None
            and old["value"] is not None
            and Decimal(new["value"]) != Decimal(old["value"])
        )
    return kind == "change" and new["line"] != old["line"]


def preview(sample: Data, raw: object) -> Data:
    response: Data = {
        "line": "",
        "count": 0,
        "numbers": [],
        "error": "",
        "result": None,
    }
    try:
        rule = _rule(raw)
        found = _extract(sample["source"], rule)
        response.update({k: found[k] for k in ("line", "count", "numbers")})
        response["result"] = _evaluate(rule, found, sample["at"])
    except InvalidPage as error:
        response["error"] = str(error)
    return response


def prepare(state: Data, sample: Data, cmd: Data) -> None:
    # No copy of the rest of the file, or any unrelated evidence, in SQLite.
    source = state["sources"][0]
    rule = _rule(cmd.get("rule"))
    found = _extract(source, rule)
    baseline = _evaluate(rule, found, sample["at"])
    if rule["kind"] in _NUMERIC:
        rule["shape"] = found["shape"]
    state.update(edition=1, headline=baseline["headline"], rule=rule, reading=baseline)
    source.update(text="", links=[])


def record(db: sqlite3.Connection, item: Data, now: float) -> None:
    reading = item["state"]["reading"]
    rec.event(db, item, "page.reading", now, reading=reading)
    if reading["alert"]:
        rec.notify(db, item, now, "reading-" + uuid4().hex)


def observe(
    db: sqlite3.Connection, item: Data, source: Data, now: float, *, full: bool
) -> None:
    state = item["state"]
    rule = state["rule"]
    last = state["reading"]
    try:
        reading = _evaluate(rule, _extract(source, rule), now, last)
    except InvalidPage as exc:
        rec.ready(db, item, now, error=str(exc))
        return
    if _different(rule["kind"], last, reading):
        state.update(
            reading=reading, edition=reading["edition"], headline=reading["headline"]
        )
        item = rec.save(db, item, now)
        record(db, item, now)
    elif not full:
        return
    rec.ready(db, item, now, checked=now, retry=now + interval(state))


def interval(state: Data) -> float:
    return (
        8 if state["sources"][0]["type"] == "file" else rec.interval(state["sources"])
    )
