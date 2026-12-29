"""The owner can teach a method without giving away the project that proved it."""

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from dqx.app import delegation, items
from dqx.app.commands import setup
from dqx.app.pages import methods, records
from dqx.app.pages.compose import Data, InvalidPage
from dqx.runtime.events import emit, select
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import RequestIdConflict
from evals.clock import Clock
from tests import pages


def _seed(db: sqlite3.Connection) -> None:
    for key, title in (("trip", "大阪 · 本机示例"), ("other", "下一次出行")):
        state = {
            "edition": 3,
            "sources": [{"text": "仅原资料中的数量 7300"}],
            "headline": "原项目的内部说明",
            "aside": "不要显示的惊喜",
        }
        project = items.insert(db, records.SESSION, key, "dqx", title, state, 100)
        emit(db, records.SESSION, project["thread"], "item.updated", project, 100)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[SQLiteStore]:
    async with SQLiteStore(tmp_path, Clock(101)) as db:
        await setup(db)
        await methods.setup(db)
        await db.transaction(_seed)
        yield db


def _form(rid: str = "confirm", **kwargs: object) -> Data:
    return {
        "project": "trip",
        "revision": 1,
        "request_id": rid,
        "title": "少换乘",
        "rule": "先确认电梯和换乘次数，再核对含税总价。",
        "when": "带老人出行、全家旅行",
        "except": "独自出差，自己出行",
        **kwargs,
    }


def _ref(card: Data) -> Data:
    return {"id": card["id"], "version": card["version"]}


async def _suggest(store: SQLiteStore, text: str) -> list[Data]:
    return await store.transaction(lambda db: methods.suggest(db, text), read=True)


async def _accept(store: SQLiteStore, ref: Data) -> Data:
    return await store.transaction(lambda db: methods.accept(db, ref), read=True)


async def test_local_match_and_explicit_acceptance_keep_old_project_on_device(
    store: SQLiteStore,
) -> None:
    card = await methods.act(store, _form())
    assert "大阪" in card["example"] and "第 3 版" in card["example"]
    assert [card] == await _suggest(store, "带老人去京都玩三天")
    assert [card] == await _suggest(store, "请安排一次全家旅行")
    assert await _suggest(store, "独自出差，想查一下和全家旅行有何区别") == []
    for fragment in ("", "大阪", "少换乘", "电梯", "惊喜", "报销本月餐费"):
        assert await _suggest(store, fragment) == []
    assert all(
        text not in json.dumps(card, ensure_ascii=False)
        for text in ("惊喜", "7300", "内部说明")
    )
    accepted = await _accept(store, _ref(card))
    assert accepted == {
        field: _form()[field] for field in ("title", "rule", "when", "except")
    }
    with pytest.raises(InvalidPage):
        await _accept(store, {**_ref(card), "example": "forged"})
    with pytest.raises(InvalidPage):
        await _accept(store, {"id": card["id"], "version": True})


async def test_search_boundaries_and_specificity_are_local_and_bounded(
    store: SQLiteStore,
) -> None:
    specific = await methods.act(store, _form("one", when="public release notes"))
    for i in range(4):
        await methods.act(store, _form(str(i), title=f"提示 {i}", when="release"))
    found = await _suggest(store, 'Review ＰＵＢＬＩＣ "Release" -notes')
    assert [card["title"] for card in found] == [specific["title"], "提示 3", "提示 2"]
    assert not await _suggest(store, "prerelease notes")
    assert not await _suggest(store, "发布公告")


async def test_only_an_adopted_rule_reaches_the_helper_and_the_page_writer(
    store: SQLiteStore,
) -> None:
    """Run a real parent/child handoff. Capture inputs without calling a model."""
    prompts: list[str] = []

    class Capture:
        def write(self, prompt: str) -> str:
            prompts.append(prompt)
            if len(prompts) == 1:
                return '{"answer":"请向车站核实。"}'
            return json.dumps(
                {
                    "title": "京都行程",
                    "summary": "车站情况待确认。",
                    "sections": [
                        {
                            "id": "plan",
                            "title": "出门",
                            "kind": "note",
                            "rows": [{"id": "first", "text": "请看车站地图。"}],
                        }
                    ],
                }
            )

    directory = await pages.initialize(store)
    reader = await pages.member(directory, "reader", "资料员", "核对原文。")
    library = pages.library(directory, Capture().write)
    runtime = library.runtime
    saved = await methods.act(store, _form())
    goal = "带老人去京都玩三天"
    (match,) = await _suggest(store, goal)
    request = {"request_id": "new", "goal": goal}
    picked = await library.act(
        None,
        {
            **request,
            "method": _ref(match),
            "team": {"lead": "dqx", "helpers": [reader], "mode": "page"},
        },
    )
    await methods.act(store, {"request_id": "off", **_ref(saved), "active": False})
    with pytest.raises(InvalidPage, match="已停用"):
        await library.act(
            None, {**request, "request_id": "late", "method": _ref(match)}
        )

    async def finish() -> None:
        for _ in range(5):
            open_turns = await store.open_turns()
            if not open_turns:
                return
            for turn in open_turns:
                await runtime._execute(turn)
            await delegation.drain(store)
        pytest.fail("expected the delegated task and its parent to finish")

    await finish()
    assert len(prompts) == 2
    for prompt in prompts:
        assert saved["rule"] in prompt
        assert saved["except"] in prompt
        for private in ("大阪 · 本机示例", "仅原资料中的数量 7300", "不要显示的惊喜"):
            assert private not in prompt
    published = await store.transaction(
        lambda db: records.get(db, picked["id"]), read=True
    )
    assert published["state"]["page"]["title"] == "京都行程"
    alternative = await methods.act(
        store, _form("different", title="别的做法", rule="预留半天给市内步行。")
    )
    assert await _suggest(store, goal) == [alternative]
    await library.act(None, {**request, "request_id": "fresh"})
    await finish()
    assert len(prompts) == 3 and saved["rule"] not in prompts[-1]
    assert alternative["rule"] not in prompts[-1]


async def test_changing_the_source_between_preview_and_commit_requires_reconfirmation(
    store: SQLiteStore,
) -> None:
    def update(db: sqlite3.Connection) -> None:
        project = records.get(db, "trip")
        project["state"]["edition"] += 1
        records.save(db, project, 103)

    await store.transaction(update)
    with pytest.raises(items.Conflict):
        await methods.act(store, _form())
    assert await store.transaction(methods.library, read=True) == []
    saved = await methods.act(store, _form(revision=2))
    assert "第 4 版" in saved["example"]
    with pytest.raises(InvalidPage, match="找不到"):
        await methods.act(store, _form("no-match", project="missing"))


async def test_simultaneous_edits_cannot_leave_two_current_versions(
    store: SQLiteStore,
) -> None:
    first = await methods.act(store, _form())
    a = _form("rev-a", **_ref(first), project="other", rule="先核对有无直达线路。")
    b = _form("rev-b", **_ref(first), project="other", rule="先比较无障碍线路。")
    outcome = await asyncio.gather(
        methods.act(store, a), methods.act(store, b), return_exceptions=True
    )
    assert sum(isinstance(result, InvalidPage) for result in outcome) == 1
    (current,) = await store.transaction(methods.library, read=True)
    assert current in outcome and current["version"] == 2
    assert "下一次出行" in current["example"] and current["id"] == first["id"]
    with pytest.raises(InvalidPage, match="新版"):
        await _accept(store, _ref(first))
    with pytest.raises(InvalidPage, match="新版"):
        await methods.act(
            store, {"request_id": "stale-disable", **_ref(first), "active": False}
        )
    assert (await _accept(store, _ref(current)))["rule"] == current["rule"]


async def test_recovery_and_retries_do_not_resurrect_a_disabled_version(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock(101)) as store:
        await setup(store)
        await methods.setup(store)
        await store.transaction(_seed)
        saved = await methods.act(store, _form())
        assert saved == await methods.act(store, _form())
        with pytest.raises(RequestIdConflict):
            await methods.act(store, _form(rule="这次的内容已经变了"))
        disabled = await methods.act(
            store, {"request_id": "off", **_ref(saved), "active": False}
        )
        assert not disabled["active"] and disabled["version"] == 2

    async with SQLiteStore(tmp_path, Clock(201)) as store:
        await methods.setup(store)
        assert await methods.act(store, _form()) == saved
        assert await store.transaction(methods.library, read=True) == [disabled]
        assert await _suggest(store, "全家旅行") == []
        for action in (
            _accept(store, _ref(disabled)),
            methods.act(store, _form("stale", **_ref(disabled))),
        ):
            with pytest.raises(InvalidPage, match="已停用"):
                await action
        history = await store.transaction(
            lambda db: [
                json.loads(row["data"])
                for row in select(db, "page.method", session=records.SESSION)
            ],
            read=True,
        )
        assert history == [saved, disabled]


async def test_duplicate_confirmations_share_one_card_but_other_projects_stay_independent(
    store: SQLiteStore,
) -> None:
    current = await methods.act(store, _form("a", when="weekly  review"))
    same = await methods.act(store, _form("b", when="Weekly REVIEW"))
    other = await methods.act(store, _form("c", when="Weekly review", project="other"))
    assert current == same and other["id"] != current["id"]
    assert await store.transaction(methods.library, read=True) == [other, current]


@pytest.mark.parametrize(
    "fields",
    [
        {"title": ""},
        {"title": "好" * 61},
        {"when": "、,; "},
        {"rule": "x" * 601},
        {"except": "x" * 121},
        {"revision": True},
        {"id": "invalid"},
        {"version": 1},
        {"active": True},
        {"example": "untrusted"},
        {"rule": "token=" + "sample" * 4 + "018"},
    ],
)
async def test_invalid_or_secret_bearing_methods_are_not_saved(
    store: SQLiteStore, fields: Data
) -> None:
    with pytest.raises(InvalidPage):
        await methods.act(store, _form(**fields))
    assert await store.transaction(methods.library, read=True) == []
