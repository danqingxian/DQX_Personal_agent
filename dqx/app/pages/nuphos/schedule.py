"""Compute a local preview only. No timers, accounts or jobs are created.

Copyright 2026 Zeabur Inc. (Apache-2.0). Ported and modified for DQX from
Nuphos cron-v4-fields.ts, cron-v4.ts, cron.ts, composio-triggers.ts (event
descriptions only) and schedule-description.ts.
Python uses zoneinfo for wall times. See packages/ORIGIN.md for revisions.
"""

import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .common import BundleError, Data

_MONTHS = (
    "",
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
_WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_DAYS = (0, 31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_CRON_ERROR = "这个周期无法计算，请检查五段式 cron、日期和步长。"
_EVENT_ERROR = "尚未接入此账户事件，不能自动触发。"
_EVENTS = {
    "gmail.new_message": "Gmail 收到新邮件时",
    "google-calendar.event_starting_soon": "Google 日历中的活动即将开始时",
    "google-calendar.event_created": "Google 日历新增活动时",
    "google-calendar.event_updated": "Google 日历活动变更时",
    "google-calendar.event_canceled": "Google 日历活动取消时",
}


def zone(name: object) -> ZoneInfo:
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[A-Za-z0-9_+/-]{1,100}", name)
        or name in {"localtime", "posixrules", "Factory"}
        or name.startswith(("posix/", "right/"))
    ):
        raise BundleError("请选择有效的 IANA 时区。")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise BundleError("请选择有效的 IANA 时区。") from None


def _field(
    raw: str, low: int, high: int, *, aliases: tuple[str, ...] = (), day: bool = False
) -> list[int]:
    """Return the v4 numeric values. A negative value represents a last day."""
    weekday = aliases == _WEEKDAYS
    if aliases:

        def replace(match: re.Match[str]) -> str:
            word = match.group().lower()
            if word not in aliases:
                raise BundleError(_CRON_ERROR)
            return str(aliases.index(word))

        raw = re.sub("[A-Za-z]{3}", replace, raw)
    values: list[int] = []
    for atom in raw.split(","):
        if day and atom == "L":
            values.append(-1)
            continue
        if weekday and re.fullmatch("[0-7]L", atom):
            values.append(-(int(atom[0]) % 7 + 1))
            continue
        if weekday and atom == "L":
            # v4 tolerates bare L only if all numeric weekdays already match.
            values.append(-8)
            continue
        start, slash, step = atom.partition("/")
        if slash and not re.fullmatch("[0-9]+", step):
            raise BundleError(_CRON_ERROR)
        interval = int(step) if slash else 1
        if start == "*" or (start == "?" and (day or weekday)):
            start = f"{low}-{high}"
        if not re.fullmatch("[0-9]+(-[0-9]+)?", start) or interval < 1:
            raise BundleError(_CRON_ERROR)
        left, dash, right = start.partition("-")
        first = int(left)
        last = int(right) if dash else high if slash else first
        if not low <= first <= last <= high:
            raise BundleError(_CRON_ERROR)
        if not dash and not slash:
            values.append(first % 7 if weekday else first)
            continue
        # Cron-parser 4 adds Sunday before stepping through a range ending in 7.
        group = [0] if weekday and last % 7 == 0 else []
        group.extend(i for i in range(first, last + 1, interval) if i not in group)
        values.extend(group)
    if weekday and -8 in values and not set(range(7)).issubset(values):
        raise BundleError(_CRON_ERROR)
    return values


@dataclass(frozen=True)
class _Cron:
    minutes: list[int]
    hours: list[int]
    days: list[int]
    months: list[int]
    weekdays: list[int]
    nth: int

    def matches(self, current: date) -> bool:
        if current.month not in self.months:
            return False
        if self.nth and (current.day + 6) // 7 != self.nth:
            return False
        last = monthrange(current.year, current.month)[1]
        weekday = (current.weekday() + 1) % 7
        dom = current.day in self.days or (-1 in self.days and current.day == last)
        dow = weekday in self.weekdays or (
            -(weekday + 1) in self.weekdays and current.day + 7 > last
        )
        # The upstream matcher decides wildcard status by count, including
        # duplicate atoms. Removing duplicates here can change which days run.
        if len(self.weekdays) == 8:
            return dom
        if len(self.days) >= _DAYS[current.month]:
            return dow
        return dom or dow

    def next_after(self, after: float, tz: ZoneInfo) -> float:
        current = datetime.fromtimestamp(after, tz)
        for offset in range(10_001):
            day = current.date() + timedelta(days=offset)
            if not self.matches(day):
                continue
            start = datetime(day.year, day.month, day.day, tzinfo=tz)
            end = start.replace(hour=23, minute=59)
            # A forward clock change can put 02:45 after 03:00. Only on
            # transition dates do we need to compare all the actual instants.
            transition = start.utcoffset() != end.utcoffset()
            first = None
            for hour in self.hours:
                for minute in self.minutes:
                    if (
                        not transition
                        and not offset
                        and (hour, minute) <= (current.hour, current.minute)
                    ):
                        continue
                    # fold=0 runs the repeated hour once. An absent spring time
                    # advances by the size of the time-zone gap.
                    due = start.replace(hour=hour, minute=minute).timestamp()
                    if due > after and (first is None or due < first):
                        if not transition:
                            return due
                        first = due
            if first is not None:
                return first
        raise BundleError("接下来一万天内没有符合条件的日期。")


def cron(expression: object) -> _Cron:
    if (
        not isinstance(expression, str)
        or len(expression) > 200
        or len(expression.split()) != 5
    ):
        raise BundleError(_CRON_ERROR)
    minute, hour, day, month, weekday = expression.split()
    weekday, marker, index = weekday.partition("#")
    if marker and (re.search("[,/-]", weekday) or not re.fullmatch("[1-5]", index)):
        raise BundleError(_CRON_ERROR)
    nth = int(index) if marker else 0
    days = _field(day, 1, 31, day=True)
    months = _field(month, 1, 12, aliases=_MONTHS)
    weekdays = _field(weekday, 0, 7, aliases=_WEEKDAYS)
    if len(months) == 1:
        days = [d for d in days if d <= _DAYS[months[0]]]
    if not days:
        raise BundleError(_CRON_ERROR)
    if len(weekdays) == 8:
        # Detect impossible month/day combinations without a multi-year scan.
        possible = {_DAYS[m] for m in months}
        if 2 in months:
            possible.add(28)
        if not any(
            d <= end and (not nth or (d + 6) // 7 == nth)
            for end in possible
            for d in (end if v == -1 else v for v in days)
        ):
            raise BundleError(_CRON_ERROR)
    return _Cron(
        sorted(set(_field(minute, 0, 59))),
        sorted(set(_field(hour, 0, 23))),
        days,
        months,
        weekdays,
        nth,
    )


def interval(seconds: object) -> int:
    if type(seconds) is not int or not 180 <= seconds <= 365 * 86400:
        raise BundleError("间隔应为 180 秒到 365 天之间的整数秒。")
    return seconds


def _schedule(routine: Data) -> Data:
    spec = routine.get("schedule") if isinstance(routine, dict) else None
    if not isinstance(spec, dict) or spec.get("kind") not in (
        "cron",
        "interval",
        "event",
    ):
        raise BundleError("缺少可识别的日程。")
    return spec


def next_due(routine: Data, after: float, time_zone: str | None = None) -> float:
    """First Unix second strictly after the anchor. A preview never enables a job."""
    spec = _schedule(routine)
    if spec["kind"] == "event":
        raise BundleError(_EVENT_ERROR)
    tz = zone(routine.get("timeZone", "UTC") if time_zone is None else time_zone)
    if type(after) not in (int, float) or not -62135596800 <= after < 253402300800:
        raise BundleError("请提供有效的起算时间（Unix 秒）。")
    if spec["kind"] == "interval":
        return float(after + interval(spec.get("seconds")))
    parsed = cron(spec.get("expression"))
    try:
        return parsed.next_after(after, tz)
    except BundleError:
        raise
    except (OverflowError, OSError, ValueError):
        raise BundleError("起算时间超出可计算范围。") from None


def describe(routine: Data, time_zone: str | None = None) -> str:
    """Describe the actual selected zone. Retain unusual cron syntax verbatim."""
    spec = _schedule(routine)
    if spec["kind"] == "event":
        event = str(spec.get("event", ""))
        config = spec.get("config")
        if event == "google-calendar.event_starting_soon" and isinstance(config, dict):
            before = config.get("minutesBeforeStart")
            if type(before) is int and 1 <= before <= 1440:
                return f"Google 日历活动开始前 {before} 分钟"
        return _EVENTS.get(event, "账户事件 · " + event)
    if spec["kind"] == "interval":
        seconds = interval(spec.get("seconds"))
        for unit, label in ((86400, "天"), (3600, "小时"), (60, "分钟"), (1, "秒")):
            if seconds % unit == 0:
                return f"每 {seconds // unit} {label}"
    tz = zone(routine.get("timeZone", "UTC") if time_zone is None else time_zone)
    expression = str(spec.get("expression", ""))
    fallback = f"{expression} · {tz.key}"
    try:
        cron(expression)
    except BundleError:
        return fallback
    minute, hour, day, month, weekday = expression.split()
    if day != "*" or month != "*":
        return fallback
    if weekday == "*" and hour == "*":
        if minute == "*":
            return "每分钟"
        if re.fullmatch(r"\*/[0-9]+", minute) and 60 % int(minute[2:]) == 0:
            return f"每 {minute[2:]} 分钟"
        if minute.isdecimal():
            return f"每小时第 {minute.zfill(2)} 分 · {tz.key}"
    if not minute.isdecimal() or not hour.isdecimal():
        return fallback
    if weekday == "*":
        when = "每天"
    elif weekday == "1-5" or weekday.upper() == "MON-FRI":
        when = "周一至周五"
    elif re.fullmatch("[0-7](,[0-7])*", weekday):
        days = dict.fromkeys(int(d) % 7 for d in weekday.split(","))
        when = "每周" + "、".join("日一二三四五六"[d] for d in days)
    else:
        return fallback
    return f"{when} {hour.zfill(2)}:{minute.zfill(2)} · {tz.key}"
