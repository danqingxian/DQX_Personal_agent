"""Validate the same wall time at consent and again at execution."""

import re
from datetime import datetime
from typing import Any

from dqx.runtime.types import InvalidCommand

_FORMAT = "deadline must be ISO local time with offset, e.g. 2027-02-12T15:00:00+08:00"


def deadline(args: dict[str, Any], now: float) -> float:
    """Accept a future wall time with its offset and check a named weekday.

    The error names what to fix: a tool can hand it straight back to the model.
    """
    value = args.get("deadline")
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-5][0-9])",
        value,
    ):
        raise InvalidCommand(_FORMAT)
    try:
        dt = datetime.fromisoformat(value)
        stamp = dt.timestamp()
    except (ValueError, OverflowError) as exc:
        raise InvalidCommand(_FORMAT) from exc
    if stamp <= now:
        raise InvalidCommand(f"deadline {value} has already passed")
    weekday = args.get("weekday", dt.isoweekday())
    if type(weekday) is not int:
        raise InvalidCommand("weekday must be an integer, Monday=1 to Sunday=7")
    if weekday != dt.isoweekday():
        # Models sometimes count Monday as 0. Naming both numbers shows which one is off.
        raise InvalidCommand(
            f"weekday {weekday} does not match deadline {dt.date()}, "
            f"which is weekday {dt.isoweekday()} (Monday=1, Sunday=7). Check both."
        )
    return stamp
