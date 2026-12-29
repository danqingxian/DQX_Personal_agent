"""Native records, owner-selected rows and the round trip back to the source app."""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from dqx.app.pages import spaces
from dqx.app.pages.spaces import Data
from dqx.app.sources import SourceError
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests import pages


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(spaces.SCHEMA)
        yield db


def _trip() -> Data:
    return {
        "id": "osaka",
        "title": "大阪跨年",
        "destination": "大阪",
        "start": "2026-12-31",
        "end": "2027-01-02",
        "cover": {"dataUrl": "cover-private"},
        "activities": [
            {"id": "train", "date": "2026-12-31", "title": "取车票", "time": "12:30"}
        ],
        "entries": [
            {
                "id": "walk",
                "date": "2027-01-01",
                "title": "清晨",
                "text": "街上很安静",
                "photos": [{"dataUrl": "jpeg-private", "path": "/private/photo"}],
            }
        ],
        "packing": [{"id": "key", "name": "公寓钥匙", "done": False}],
    }


def _journal(*trips: Data) -> Data:
    return {"travel-journal": {"schema": 1, "lang": "zh-CN", "trips": list(trips)}}


async def test_writeback_uses_preview_revision_and_survives_restart(
    tmp_path: Path,
) -> None:
    clock = Clock(1797402000)
    async with SQLiteStore(tmp_path, clock) as store:

        def prepare(db: sqlite3.Connection) -> tuple[str, str]:
            db.execute(spaces.SCHEMA)
            key = spaces.create(db, "travel-journal", "我的手帐", clock.now())["id"]
            second = spaces.create(db, "travel-journal", "另一本", clock.now())["id"]
            spaces.save(db, key, 0, _journal(_trip()), clock.now())
            return key, second

        key, second = await store.transaction(prepare)
        before = await store.transaction(
            lambda db: spaces.destinations(db, key), read=True
        )
        assert [r["id"] for r in before["targets"]] == [
            "osaka:2026-12-31",
            "osaka:2027-01-01",
            "osaka:2027-01-02",
        ]

        def insert(db: sqlite3.Connection) -> Data:
            return spaces.append(
                db,
                key,
                before["version"],
                before["targets"][1]["id"],
                "中之岛散步",
                "回酒店取行李",
                clock.now(),
            )

        reply = await store.transaction(insert)
        assert reply["title"].endswith("2027-01-01")
        with pytest.raises(spaces.Conflict):
            await store.transaction(insert)
        with pytest.raises(spaces.Conflict):
            await store.transaction(
                lambda db: spaces.save(db, key, 1, _journal(), clock.now())
            )

    async with SQLiteStore(tmp_path, clock) as store:
        state = await store.transaction(lambda db: spaces.load(db, key), read=True)
        assert state["version"] == 2
        trip = state["value"]["travel-journal"]["trips"][0]
        event = trip["activities"].pop()
        assert trip == _trip()
        assert event["title"] == "中之岛散步" and event["note"] == "回酒店取行李"
        assert event["time"] == "" and event["date"] == "2027-01-01"
        assert not (
            await store.transaction(lambda db: spaces.load(db, second), read=True)
        )["value"]
        catalog = await store.transaction(spaces.instances, read=True)
        assert all("value" not in meta for meta in catalog)


def test_follow_only_one_day_across_edits_and_identical_trip_names(
    db: sqlite3.Connection,
) -> None:
    key = spaces.create(db, "travel-journal", "", 1)["id"]
    trip = _trip()
    other = dict(_trip(), id="second", entries=[])
    spaces.save(db, key, 0, _journal(trip, other), 2)
    report = spaces.view(db, key)
    assert report["version"] == 1 and len(report["rows"]) == 6
    first, journal, free = report["rows"][:3]
    assert [r["planned"] for r in (first, journal, free)] == [1, 0, 0]
    assert first["lines"] == ["12:30 取车票"]
    assert free["lines"] == [] and "街上很安静" in journal["lines"][0]
    assert journal["trip"] == "大阪跨年"
    row = report["rows"][1]
    selected = spaces.snapshot(db, key, row["id"])
    assert selected.text == row["text"] and "街上很安静" in selected.text
    assert "取车票" not in selected.text and "公寓钥匙" not in selected.text
    assert "公寓钥匙" in spaces.snapshot(db, key).text
    public = json.dumps([report, spaces.snapshot(db, key).text], ensure_ascii=False)
    assert "private" not in public and "dataUrl" not in public
    trip["cover"] = "lake"
    trip["activities"][0]["title"] = "改签"
    trip["entries"][0]["photos"] = []
    spaces.save(db, key, 1, _journal(other, trip), 3)
    assert spaces.snapshot(db, key, row["id"]).digest == selected.digest
    trip["entries"][0]["text"] = "下雪了"
    spaces.save(db, key, 2, _journal(other, trip), 4)
    assert "下雪了" in spaces.snapshot(db, key, row["id"]).text
    spaces.save(db, key, 3, _journal(other), 5)
    with pytest.raises(SourceError, match="找不到"):
        spaces.snapshot(db, key, row["id"])
    with pytest.raises(SourceError):
        spaces.append(db, key, 4, row["id"], "走走", "", 6)
    assert spaces.view(db, key)["version"] == 4


def test_habit_preserves_the_actual_name_and_tracks_changes(
    db: sqlite3.Connection,
) -> None:
    key = spaces.create(db, "habit-tracker", "", 1)["id"]
    now = 1797402000
    for text in ("分成\n两行", "🌱" * 36):
        with pytest.raises(SourceError):
            spaces.append(db, key, 0, key, "", text, now)
    reply = spaces.append(db, key, 0, key, "晚饭后", "散步十分钟", now)
    state = spaces.load(db, key)
    habit = state["value"]["habit-tracker"]["habits"][0]
    assert (
        reply["text"] == "" and reply["label"] == habit["name"] == "晚饭后 · 散步十分钟"
    )
    assert habit["time"] == "" and habit["start"] == date.fromtimestamp(now).isoformat()
    before = spaces.snapshot(db, key, habit["id"])
    habit["checks"][habit["start"]] = True
    spaces.save(db, key, 1, state["value"], now + 1)
    row = spaces.view(db, key)["rows"][0]
    assert row["checks"] == [habit["start"]] and "已打卡 1 次" in row["summary"]
    assert spaces.snapshot(db, key, habit["id"]).digest != before.digest


def test_ledger_keeps_integer_cents_and_has_no_free_text_destination(
    db: sqlite3.Connection,
) -> None:
    key = spaces.create(db, "money-desk", "", 1)["id"]
    meal = {
        "id": "a",
        "date": "2026-12-31",
        "kind": "expense",
        "category": "food",
        "cents": 10,
        "note": "茶",
    }
    ledger = {
        "money-desk": {
            "schema": 1,
            "lang": "zh-CN",
            "records": [
                meal,
                dict(meal, id="b", cents=20, note="水"),
                dict(
                    meal,
                    id="c",
                    kind="income",
                    category="gift",
                    date="2027-01-01",
                    cents=888,
                    note="红包",
                ),
            ],
        }
    }
    spaces.save(db, key, 0, ledger, 2)
    report = spaces.view(db, key)
    assert "收入 8.88 元" in report["summary"] and "支出 0.30 元" in report["summary"]
    assert report["rows"][0]["cents"] == 888
    assert "红包" not in spaces.snapshot(db, key, "a").text
    assert "2026-12 人民币收入 0.00 元，支出 0.30 元" in spaces.snapshot(db, key).text
    assert not spaces.destinations(db, key)["targets"]
    with pytest.raises(SourceError):
        spaces.append(db, key, 1, "a", "改金额", "200", 3)
    with pytest.raises(SourceError):
        spaces.save(db, key, 1, _journal(_trip()), 4)
    meal["cents"] = 0.1
    with pytest.raises(SourceError):
        spaces.save(db, key, 1, ledger, 5)
    assert spaces.view(db, key) == report


def test_invalid_day_or_duplicate_trip_never_replaces_a_valid_record(
    db: sqlite3.Connection,
) -> None:
    key = spaces.create(db, "travel-journal", "", 1)["id"]
    spaces.save(db, key, 0, _journal(_trip()), 1)
    for target in (
        "osaka:2026-12-30",
        "osaka:2027-01-03",
        "missing:2027-01-01",
        "osaka:2027-02-30",
    ):
        with pytest.raises(SourceError):
            spaces.append(db, key, 1, target, "添加", "", 2)
    with pytest.raises(SourceError):
        spaces.save(db, key, 1, _journal(_trip(), _trip()), 3)
    assert spaces.load(db, key) == {"version": 1, "value": _journal(_trip())}


@pytest.mark.parametrize("kind", ["money-desk", "habit-tracker", "travel-journal"])
def test_bundles_have_a_unique_script_nonce_and_no_host_identity(kind: str) -> None:
    response = spaces.frame(kind)
    html = bytes(response.body).decode()
    policy = response.headers["content-security-policy"]
    nonce = re.search(r"script-src \'nonce-([^\']+)\'", policy)
    assert nonce is not None and html.count(f'nonce="{nonce[1]}"') == 1
    assert nonce[1] not in spaces.frame(kind).headers["content-security-policy"]
    assert "connect-src 'none'" in policy and "form-action 'none'" in policy
    assert "sandbox allow-scripts allow-forms;" in policy
    assert "allow-same-origin" not in policy
    assert "/Users/" not in html and "dqx.space.connect" in html


async def test_only_the_selected_day_can_wake_and_receive_a_project_update(
    tmp_path: Path,
) -> None:
    """Run the real material reader, follower, command receipt and runtime together."""
    from dqx.app.pages import apps, records
    from dqx.app.pages.compose import InvalidPage
    from dqx.app.pages.follow import Follower
    from dqx.app.pages.materials import Materials

    seen: list[str] = []

    class Writer:
        def write(self, prompt: str) -> str:
            seen.append(prompt)
            text = "已加入当天" if "星桥夜灯" in prompt else "沿河走走"
            return json.dumps(
                {
                    "title": "元旦行程",
                    "summary": "第二天",
                    "sections": [
                        {
                            "id": "plan",
                            "kind": "note",
                            "title": "晚上",
                            "rows": [{"id": "idea", "label": "散步", "text": text}],
                        }
                    ],
                }
            )

    clock = Clock(100)
    async with SQLiteStore(tmp_path, clock) as store:
        materials = Materials(store)
        library = pages.library(await pages.initialize(store), Writer().write)
        runtime = library.runtime
        follow = Follower(store, runtime, materials)
        instance = await store.transaction(
            lambda db: spaces.create(db, "travel-journal", "", clock.now())
        )
        key = instance["id"]
        trip = _trip()
        await store.transaction(
            lambda db: spaces.save(db, key, 0, _journal(trip), clock.now())
        )
        target = "osaka:2027-01-01"
        await library.act(
            None,
            {
                "request_id": "new",
                "goal": "元旦晚饭后做什么",
                "watch": True,
                "sources": [
                    {
                        "type": "space",
                        "instance": key,
                        "name": instance["title"],
                        "row": target,
                    }
                ],
            },
        )

        async def publish() -> Data:
            (queued,) = (await store.snapshot("pages")).turns
            await runtime._execute(queued)
            (project,) = (await library.snapshot())["pages"]
            return project

        first = await publish()
        assert len(seen) == 1 and "街上很安静" in seen[0]
        source = first["sources"][0]["id"]

        def options(db: sqlite3.Connection) -> Data:
            return apps.prepared(db, records.get(db, first["id"]), source)

        preview = await store.transaction(options, read=True)
        assert [r["id"] for r in preview["targets"]] == [target]

        trip["activities"][0]["title"] = "只改前一天"
        await store.transaction(
            lambda db: spaces.save(db, key, 1, _journal(trip), clock.now())
        )
        clock.advance_to(first["due"])
        await follow.poll()
        assert not await store.open_turns()
        command = {
            "revision": first["revision"],
            "version": preview["version"],
            "target": target,
            "source": source,
            "row": "idea",
            "label": "看星桥夜灯",
            "text": "沿河走走",
            "request_id": "write",
        }
        with pytest.raises(spaces.Conflict):
            await apps.append(store, first["id"], command)
        command["version"] = 2
        with pytest.raises(InvalidPage):
            await apps.append(
                store, first["id"], command | {"target": "osaka:2026-12-31"}
            )
        saved = await apps.append(store, first["id"], command)
        assert await apps.append(store, first["id"], command) == saved
        assert len((await store.transaction(options, read=True))["history"]) == 1
        clock.advance_to(clock.now() + 12)
        await follow.poll()
        update = await publish()
        assert len(seen) == 2 and "星桥夜灯" in seen[1] and update["unread"]
        assert all(
            token not in "\n".join(seen)
            for token in ("公寓钥匙", "取车票", "只改前一天", "jpeg-private")
        )

        await store.transaction(
            lambda db: spaces.save(db, key, 3, _journal(), clock.now())
        )
        clock.advance_to(update["due"])
        await follow.poll()
        (stopped,) = (await library.snapshot())["pages"]
        assert stopped["status"] == "error" and "找不到" in stopped["error"]
        assert stopped["sources"] == update["sources"]
        assert len(seen) == 2 and not await store.open_turns()
