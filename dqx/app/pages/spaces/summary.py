"""Project named business fields. Never hand raw Space JSON to the model."""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from dqx.app.sources import Snapshot, SourceError
from dqx.app.sources.common import excerpt

type Data = dict[str, Any]

# Labels and validation follow the pinned applications' src/domain.mjs.
_CATEGORIES = {
    "food": "餐饮美食",
    "shopping": "购物消费",
    "transport": "交通出行",
    "home": "居家账单",
    "health": "健康医疗",
    "fun": "休闲娱乐",
    "other": "其他支出",
    "salary": "工资收入",
    "extra": "额外收入",
    "gift": "礼物红包",
}
_TEMPLATES = {
    "water": "好好喝水",
    "read": "读几页书",
    "move": "动一动身体",
    "mind": "静心一刻",
    "sleep": "早点休息",
    "walk": "出门走走",
}
_COLORS = {"#709fb1", "#b89b75", "#9eab83", "#c58c76", "#9596b0", "#87a297"}


@dataclass(slots=True)
class Projection:
    summary: str
    rows: list[Data]
    text: str


def _text(value: object) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise ValueError
    return value.strip()


def _day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError
    return value


def _items(data: Data, key: str) -> list[Data]:
    rows = data[key]
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError
    # A record must have a unique opaque key. Indices and labels change on edits.
    ids = {row["id"] for row in rows}
    if len(ids) != len(rows) or any(
        not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", key) for key in ids
    ):
        raise ValueError
    return rows


def _amount(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d} 元"


def _money(data: Data) -> Projection:
    months: dict[str, list[int]] = {}
    rows: list[Data] = []
    for record in sorted(
        _items(data, "records"), key=lambda r: r["date"], reverse=True
    ):
        day = _day(record["date"])
        amount = record["cents"]
        if type(amount) is not int or not 0 < amount < 2**53:
            raise ValueError
        side = {"income": 0, "expense": 1}[record["kind"]]
        if (record["category"] in {"salary", "extra", "gift"}) != (side == 0):
            raise ValueError
        months.setdefault(day[:7], [0, 0])[side] += amount
        category = _CATEGORIES[record["category"]]
        note = _text(record["note"])
        description = (
            f"{category} · {'收入' if side == 0 else '支出'} {_amount(amount)}"
        )
        rows.append(
            {
                "id": record["id"],
                "date": day,
                "title": note or category,
                "cents": amount,
                "direction": record["kind"],
                "category": category,
                "summary": description,
                "text": f"{day} {description} {note}".strip(),
            }
        )
    income = sum(t[0] for t in months.values())
    expense = sum(t[1] for t in months.values())
    totals = f"{len(rows)} 笔 · 收入 {_amount(income)} · 支出 {_amount(expense)}"
    lines = [
        f"{month} 人民币收入 {_amount(i)}，支出 {_amount(e)}"
        for month, (i, e) in months.items()
    ]
    lines.extend(row["text"] for row in rows)
    return Projection(totals, rows, "\n".join(lines))


def _habits(data: Data) -> Projection:
    rows: list[Data] = []
    total = 0
    for habit in _items(data, "habits"):
        name = _text(habit["name"]) or _TEMPLATES.get(
            habit.get("template") or "", "习惯"
        )
        days = habit["days"]
        if (
            habit["color"] not in _COLORS
            or not isinstance(days, list)
            or not days
            or any(type(i) is not int or not 0 <= i < 7 for i in days)
            or len(set(days)) != len(days)
            or any(type(done) is not bool for done in habit["checks"].values())
        ):
            raise ValueError
        repeats = (
            "每天"
            if len(days) == 7
            else "、".join("周" + "日一二三四五六"[i] for i in days)
        )
        dates = sorted(
            (_day(d) for d, done in habit["checks"].items() if done), reverse=True
        )
        start = _day(habit["start"])
        clock = _text(habit.get("time", ""))
        schedule = f"{repeats} {clock}".strip()
        progress = f"{schedule} · 已打卡 {len(dates)} 次"
        text = f"{name} · {start} 起 · {progress}"
        if dates:
            text += "\n打卡日 " + "、".join(dates)
        total += len(dates)
        rows.append(
            {
                "id": habit["id"],
                "date": dates[0] if dates else start,
                "title": name,
                "summary": progress,
                "text": text,
                "start": start,
                "checks": dates,
                "days": days,
                "time": clock,
            }
        )
    return Projection(
        f"{len(rows)} 个习惯 · 共打卡 {total} 次",
        rows,
        "\n".join(r["text"] for r in rows),
    )


def _travel(data: Data) -> Projection:
    rows: list[Data] = []
    lines: list[str] = []
    trips = _items(data, "trips")
    count = 0
    for trip in trips:
        start, end = (
            date.fromisoformat(_day(trip["start"])),
            date.fromisoformat(_day(trip["end"])),
        )
        length = (end - start).days + 1
        name, where = _text(trip["title"]), _text(trip["destination"])
        if not 1 <= length <= 366 or max(len(name), len(where)) > 80:
            raise ValueError
        if len(rows) + length > 10000:
            raise SourceError("这份手帐超过一万天。请分到不同手帐再保存。")
        lines.append(f"{name} · {where} · {start} 至 {end}")
        days: dict[str, list[str]] = {
            (start + timedelta(days=i)).isoformat(): [] for i in range(length)
        }
        for activity in _items(trip, "activities"):
            details = [
                _text(activity.get(k, "")) for k in ("time", "title", "place", "note")
            ]
            days[activity["date"]].append(" ".join(filter(None, details)))
            count += 1
        planned = {day: len(items) for day, items in days.items()}
        for entry in _items(trip, "entries"):
            days[entry["date"]].append(
                f"手帐 · {_text(entry['title'])} {_text(entry['text'])}"
            )
        for day, items in days.items():
            lines.extend(f"{day} {item}" for item in items)
            title = f"{name} · {day}"
            body = "\n".join(items) or "还没有安排。"
            rows.append(
                {
                    "id": f"{trip['id']}:{day}",
                    "date": day,
                    "title": title,
                    "trip": name,
                    "destination": where,
                    "planned": planned[day],
                    "lines": items,
                    "summary": " · ".join(items)[:120] or "还没有安排",
                    "text": f"{title} · {where}\n{body}",
                }
            )
        # Packing belongs to the whole trip. An individual day never grants it.
        for item in _items(trip, "packing"):
            if type(item["done"]) is not bool:
                raise ValueError
            status = "已装好" if item["done"] else "待装"
            lines.append(f"{status} · {_text(item['name'])}")
    return Projection(
        f"{len(trips)} 段旅程 · {len(rows)} 天 · {count} 项安排", rows, "\n".join(lines)
    )


def project(kind: str, value: Data) -> Projection:
    try:
        reader = {
            "money-desk": _money,
            "habit-tracker": _habits,
            "travel-journal": _travel,
        }[kind]
        if not value:
            return Projection("还没有记录。", [], "")
        data = value[kind]
        if (
            type(data["schema"]) is not int
            or data["schema"] != 1
            or data["lang"] not in ("en", "zh-CN")
        ):
            raise ValueError
        return reader(data)
    except SourceError:
        raise
    except (KeyError, ValueError, TypeError, AttributeError):
        raise SourceError("无法识别这份应用记录。请重新打开应用。") from None


def summary(kind: str, value: Data, *, title: str = "", row_id: str = "") -> Snapshot:
    report = project(kind, value)
    title = (
        title
        or {
            "money-desk": "记账工作台",
            "habit-tracker": "习惯打卡",
            "travel-journal": "旅行手帐",
        }[kind]
    )
    if row_id != "":
        for row in report.rows:
            if row["id"] == row_id:
                return excerpt("space", f"{title} · {row['title']}", row["text"])
        raise SourceError("找不到所选的那条记录。请重新选择，或停止跟进。")
    return excerpt("space", title, report.text or "还没有记录。")
