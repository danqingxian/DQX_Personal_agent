"""Join NEA station ids to names within one observation; never infer a missing reading."""

import json
import math
from datetime import datetime
from typing import Any

from .common import Snapshot, SourceError, excerpt
from .network import Response

_BASE = "https://api-open.data.gov.sg/v2/real-time/api/"
_CREDIT = "新加坡环境局 NEA / data.gov.sg · 开放数据许可 https://data.gov.sg/open-data-licence"
_OBSERVATIONS = {
    "air-temperature": ("气温", "气温", "deg C"),
    "relative-humidity": ("相对湿度", "相对湿度", "percentage"),
    "wind-speed": ("风速", "10 分钟平均风速", "knots"),
    "rainfall": ("降雨量", "5 分钟累计降雨量", "mm"),
}


def _time(value: str) -> str:
    if not datetime.fromisoformat(value).tzinfo:
        raise ValueError
    return value


def _forecast(data: dict[str, Any]) -> list[str]:
    (item,) = data["items"]
    period = item["valid_period"]
    start, end = _time(period["start"]), _time(period["end"])
    if datetime.fromisoformat(start) >= datetime.fromisoformat(end):
        raise ValueError
    areas = item["forecasts"]
    if not areas or any(not r["area"] or not r["forecast"] for r in areas):
        raise ValueError
    return [
        f"预报有效期 {start} 至 {end}",
        f"更新时间 {_time(item['update_timestamp'])}",
        *sorted(f"{r['area']} · {r['forecast']}" for r in areas),
    ]


def _observations(data: dict[str, Any], measure: str, unit: str) -> list[str]:
    (reading,) = data["readings"]
    timestamp = _time(reading["timestamp"])
    stations = {s["id"]: s["name"] for s in data["stations"]}
    values = {v["stationId"]: v["value"] for v in reading["data"]}
    available = [v for v in values.values() if v is not None]
    if (
        data["readingUnit"] != unit
        or not available
        or len(stations) != len(data["stations"])
        or len(values) != len(reading["data"])
        or not values.keys() <= stations.keys()
        or any(type(v) not in {int, float} or not math.isfinite(v) for v in available)
    ):
        raise ValueError
    rows = []
    for key, name in stations.items():
        value = f"{values[key]} {unit}" if values.get(key) is not None else "本次缺测"
        rows.append(f"{name} ({key}) · {value}")
    return [f"观测时间 {timestamp} · {measure}", *sorted(rows)]


def weather(source: Response) -> Snapshot | None:
    endpoint = source.url.removeprefix(_BASE)
    if endpoint not in _OBSERVATIONS and endpoint != "two-hr-forecast":
        return None
    try:
        payload = json.loads(source.text)
        if payload["errorMsg"]:
            raise ValueError
        if endpoint == "two-hr-forecast":
            title, rows = "两小时预报", _forecast(payload["data"])
        else:
            title, measure, unit = _OBSERVATIONS[endpoint]
            rows = _observations(payload["data"], measure, unit)
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        raise SourceError("没有取到完整的新加坡天气数据，请稍后重试。") from None
    return excerpt(
        "weather",
        f"新加坡{title} · NEA / data.gov.sg",
        "\n".join([_CREDIT, *rows]),
        source.url,
    )
