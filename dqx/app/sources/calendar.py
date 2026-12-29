"""Project iCalendar VEVENTs without expanding recurrences or exposing attendee lists."""

import re
from datetime import date, datetime, timedelta

from .common import Snapshot, SourceError, excerpt

_ESCAPES = {"n": " ", "N": " ", "\\": "\\", ";": ";", ",": ","}
_FIELDS = {
    "LOCATION": "地点",
    "STATUS": "状态",
    "DURATION": "时长",
    "RRULE": "重复规则（未展开）",
    "RDATE": "附加日期",
    "EXDATE": "排除日期",
    "RECURRENCE-ID": "原实例时间",
    "TRANSP": "忙闲",
}
_INVALID = "日历事件不完整或日期无效，请核对 .ics 文件。"
_ZONE = re.compile(r'(?i);TZID="?([^";]+)')


def _unescape(value: str) -> str:
    return re.sub(r"\\([nN\\;,])", lambda m: _ESCAPES[m[1]], value).strip()


def _day(day: date) -> str:
    return f"{day:%Y-%m-%d} 周{'一二三四五六日'[day.weekday()]}"


def _when(value: str, params: str) -> str:
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z?", value):
        raise ValueError
    dt = datetime.strptime(value.removesuffix("Z"), "%Y%m%dT%H%M%S")
    zone = _ZONE.search(params)
    suffix = "UTC" if value.endswith("Z") else zone[1] if zone else "浮动时间"
    return f"{dt:%Y-%m-%d %H:%M:%S} {suffix}"


def _span(start: tuple[str, str], end: tuple[str, str] | None) -> str:
    try:
        if re.fullmatch(r"[0-9]{8}", start[0]):
            # RFC 5545 excludes DTEND. A one-day holiday must not look like two days off.
            first = date.fromisoformat(start[0])
            last = date.fromisoformat(end[0]) - timedelta(days=1) if end else first
            if last < first:
                raise ValueError
            return (
                _day(first)
                + (f" 至 {_day(last)}" if last != first else "")
                + "（全天）"
            )
        return _when(*start) + (" 至 " + _when(*end) if end else "")
    except (ValueError, OverflowError):
        raise SourceError(_INVALID) from None


def _event(fields: list[tuple[str, str]]) -> tuple[str, str]:
    start = end = None
    summary = note = ""
    details = []
    for head, raw in fields:
        key = head.partition(";")[0].upper()
        if key == "DTSTART":
            start = raw, head
        elif key == "DTEND":
            end = raw, head
        elif key == "SUMMARY":
            summary = _unescape(raw)
        elif key == "DESCRIPTION":
            # Some public calendars distinguish holidays from observances only here.
            note = _unescape(re.split(r"\\[nN]", raw, 1)[0])
        elif key in _FIELDS:
            zone = _ZONE.search(head)
            suffix = f" {zone[1]}" if zone else ""
            details.append(f"{_FIELDS[key]} {_unescape(raw)}{suffix}")
    if not start:
        raise SourceError(_INVALID)
    line = f"{_span(start, end)} {summary or '未命名日程'}"
    if note and note != summary:
        line += f" · {note}"
    return line, " · ".join(sorted(details))


def calendar(name: str, text: str, url: str = "") -> Snapshot:
    unfolded = re.sub(r"\r?\n[ \t]", "", text.strip())
    lines = unfolded.splitlines()
    if (
        not lines
        or lines[0].upper() != "BEGIN:VCALENDAR"
        or lines[-1].upper() != "END:VCALENDAR"
    ):
        raise SourceError("请提供完整的 iCalendar 文件（.ics）。")
    stack: list[str] = []
    fields: list[tuple[str, str]] = []
    events: list[tuple[str, str]] = []
    title = name
    for line in lines:
        head, _, raw = line.partition(":")
        key = head.partition(";")[0].upper()
        if key == "BEGIN":
            stack.append(raw.upper())
        elif key == "END":
            if stack == ["VCALENDAR", "VEVENT"]:
                events.append(_event(fields))
                fields.clear()
            if not stack or stack.pop() != raw.upper():
                raise SourceError(_INVALID)
        elif stack == ["VCALENDAR"] and key == "X-WR-CALNAME":
            title = _unescape(raw) or name
        elif stack == ["VCALENDAR", "VEVENT"]:
            fields.append((head, raw))
    if stack or not events:
        raise SourceError("没有读到完整日程，请检查 .ics 文件。")
    shared = events[0][1] if all(tags == events[0][1] for _, tags in events) else ""
    output = ["全部日程 · " + shared] if shared else []
    output.extend(
        line if shared or not tags else f"{line} · {tags}"
        for line, tags in sorted(events, reverse=True)
    )
    return excerpt("calendar", title, "\n".join(output), url)
