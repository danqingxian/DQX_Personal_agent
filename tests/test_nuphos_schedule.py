"""Forward-only replay of upstream's cron-v4.test.ts and cron.test.ts.

Copyright 2026 Zeabur Inc. (Apache-2.0). Adapted for DQX, see
dqx/app/pages/nuphos/packages/ORIGIN.md.
"""

import json
from datetime import datetime
from importlib.resources import files

import pytest

from dqx.app.pages import nuphos
from dqx.app.pages.nuphos.common import Data

_ORACLE = json.loads(
    files(nuphos).joinpath("packages", "cron-v4.fixtures.json").read_bytes()
)


def _instant(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def _cron(expr: str, zone: str = "UTC") -> Data:
    return {"schedule": {"kind": "cron", "expression": expr}, "timeZone": zone}


@pytest.mark.parametrize(
    "case", _ORACLE["cases"], ids=[c["expression"] for c in _ORACLE["cases"]]
)
def test_v4_schedule_matches_upstream_forward_walk(case: Data) -> None:
    # The public schedule validator rejects aliases and seconds even when
    # the underlying parser could iterate them. Only test eligible fires.
    for tz in ("UTC", "America/New_York"):
        job = _cron(case["expression"], tz)
        after = _instant(_ORACLE["from"])
        expected = case["runs"][tz]["next"] if case["valid"] else ["error"]
        for stamp in expected:
            if stamp == "error":
                with pytest.raises(nuphos.BundleError):
                    nuphos.next_due(job, after)
                break
            after = nuphos.next_due(job, after)
            assert after == _instant(stamp)


def test_zone_override_changes_preview_without_altering_imported_schedule() -> None:
    job = nuphos.builtin()["bots"][0]["schedules"][0]
    after = _instant("2026-12-16T00:00:00Z")
    assert nuphos.next_due(job, after) == _instant("2026-12-16T08:00:00Z")
    assert nuphos.next_due(job, after, "Asia/Singapore") == _instant(
        "2026-12-17T00:00:00Z"
    )
    assert "08:00" in nuphos.describe(job, "Asia/Singapore")
    assert "Asia/Singapore" in nuphos.describe(job, "Asia/Singapore")
    assert job["timeZone"] == "UTC" and job["enabled"] is False
    with pytest.raises(nuphos.BundleError, match="时区"):
        nuphos.next_due(job, after, "Invented/Zone")


def test_seasonal_clocks_and_dst_do_not_replay_the_same_wall_time_twice() -> None:
    job = _cron("0 9 * * *", "Europe/Warsaw")
    assert nuphos.next_due(job, _instant("2026-01-15T00:00:00Z")) == _instant(
        "2026-01-15T08:00:00Z"
    )
    assert nuphos.next_due(job, _instant("2026-07-15T00:00:00Z")) == _instant(
        "2026-07-15T07:00:00Z"
    )
    repeated = _cron("30 1 * * *", "America/New_York")
    first = nuphos.next_due(repeated, _instant("2026-11-01T04:30:00Z"))
    assert first == _instant("2026-11-01T05:30:00Z")
    assert nuphos.next_due(repeated, first) == _instant("2026-11-02T06:30:00Z")
    missing = _cron("30 2 * * *", "America/New_York")
    assert nuphos.next_due(missing, _instant("2026-03-08T05:00:00Z")) == _instant(
        "2026-03-08T07:30:00Z"
    )


@pytest.mark.parametrize("seconds", [True, 179, 180.5, 365 * 86400 + 1])
def test_unsupported_intervals_never_silently_fall_back(seconds: object) -> None:
    with pytest.raises(nuphos.BundleError):
        nuphos.next_due({"schedule": {"kind": "interval", "seconds": seconds}}, 0)
