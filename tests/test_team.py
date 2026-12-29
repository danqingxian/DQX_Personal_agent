"""Real runtime, child isolation, MCP transport and storage. Only the model is scripted."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from dqx.app import delegation
from dqx.app.bots import Bots
from dqx.app.pages import assist, templates
from dqx.app.pages.compose import Data, InvalidPage
from dqx.app.pages.follow import Follower
from dqx.app.pages.library import Library
from dqx.app.pages.materials import Materials
from dqx.harness.memory import Memory
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests import pages


class Review:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.sent: list[str] = []

    def write(self, prompt: str) -> str:
        self.prompts.append(prompt)
        data = json.loads(prompt.splitlines()[-1])
        if "对话与回执" not in data:
            response = {
                "title": "印刷工作",
                "summary": "一本封面",
                "sections": [
                    {
                        "id": "facts",
                        "kind": "note",
                        "title": "费用",
                        "rows": [
                            {"id": "today", "label": "合计", "text": "总计 83 元"}
                        ],
                    }
                ],
            }
        elif len(data["对话与回执"]) == 1:
            role = data["这次任务"]["你"]
            self.sent.append(role)
            jobs = [{"name": "mcp_4_desk_read_source", "arguments": {"index": 1}}]
            if role == "算盘":
                jobs.append(
                    {
                        "name": "mcp_4_desk_calculate",
                        "arguments": {"op": "multiply", "numbers": ["41.5", "2"]},
                    }
                )
            response = {"tools": jobs}
        else:
            response = {"answer": data["这次任务"]["你"] + "的意见：核过报价。"}
        return json.dumps(response, ensure_ascii=False)


async def reviewers(directory: Bots) -> tuple[str, str]:
    return await pages.member(
        directory, "reader", "小读", "核对原文。"
    ), await pages.member(directory, "ledger", "算盘", "核算报价。")


async def complete(lib: Library) -> Data:
    for _ in range(6):
        await delegation.drain(lib.store)
        turns = await lib.store.open_turns()
        if not turns:
            break
        await asyncio.gather(*(lib.runtime._execute(t) for t in turns))
    project = (await lib.snapshot())["pages"][0]
    assert project["status"] == "ready", project
    return project


async def test_two_assistants_use_the_same_file_and_conversation_never_edits_a_page(
    tmp_path: Path,
) -> None:
    model = Review()
    async with SQLiteStore(tmp_path, Clock(1000)) as store:
        directory = await pages.initialize(store)
        lib = pages.library(directory, model.write)
        reader, ledger = await reviewers(directory)
        await Memory(store, ledger).add("pref", "preference", "仅显示新币")
        source = await pages.upload(store, "报价.txt", "A4 每份 41.5 元")
        receipt = await lib.act(
            None,
            {
                "request_id": "start",
                "goal": "印两份多少钱？",
                "sources": [source],
                "team": {
                    "lead": reader,
                    "helpers": [ledger],
                    "scope": {ledger: [0]},
                    "mode": "answer",
                },
            },
        )
        key = receipt["id"]
        await lib.act(
            key,
            {
                "request_id": "note",
                "revision": 1,
                "action": "aside",
                "writer": "tab",
                "base": 0,
                "step": 1,
                "text": "私密标记",
            },
        )
        (parent,) = await store.open_turns()
        await lib.runtime._execute(parent)
        await pages.replace(store, source, "另一个顾客报价")
        p = await complete(lib)
        assert p["edition"] == 0
        assert sorted(model.sent) == ["小读", "算盘"]
        assert len(model.prompts) == 4
        for prompt in model.prompts:
            assert "私密标记" not in prompt and "另一个顾客报价" not in prompt
            assert ("仅显示新币" in prompt) == ('"你":"算盘"' in prompt)
        entries = p["team"]["entries"]
        assert (
            sum(t["kind"] == "tool" and "A4 每份 41.5 元" in t["text"] for t in entries)
            == 2
        )
        assert any("41.5 × 2 = 83" in t["text"] for t in entries)
        assert sum(t["kind"] == "answer" for t in entries) == 2
        assert p["cost"] == 4 * 0.0000204
        await lib.act(
            key,
            {
                "action": "make",
                "text": "照熟悉的方式做成一页",
                "request_id": "go",
                "revision": p["revision"],
            },
        )
        q = await complete(lib)
        assert q["edition"] == 1 and q["team"]["mode"] == "page"
        assert "算盘的意见" in model.prompts[-1] and "小读的意见" in model.prompts[-1]
        await lib.act(
            key,
            {
                "action": "ask",
                "text": "能不能打折？",
                "bot": ledger,
                "revision": q["revision"],
                "request_id": "ask",
            },
        )
        r = await complete(lib)
        assert (q["edition"], q["sections"]) == (r["edition"], r["sections"])
        assert r["team"]["entries"][-1]["name"] == "算盘"


async def test_schedule_coalesces_missed_runs_and_can_be_disabled(
    tmp_path: Path,
) -> None:
    model = Review()
    clock = Clock(1735745400)
    async with SQLiteStore(tmp_path, clock) as store:
        directory = await pages.initialize(store)
        lib = pages.library(directory, model.write)
        c = templates.Templates(directory)
        template = await c.preview({"id": "personal-assistant"})
        (profile,) = await c.install(
            {"preview": template["preview"], "request_id": "install"}
        )
        schedule = next(r for r in profile["routines"] if r["supported"])
        team = {"lead": profile["name"], "helpers": [], "mode": "page"}
        await lib.act(
            None,
            {
                "request_id": "start",
                "goal": "这周末的印刷",
                "sources": [],
                "team": team,
            },
        )
        p = await complete(lib)
        assert "routine" not in p["team"]
        await lib.act(
            p["id"],
            {
                "action": "cadence",
                "days": [1, 2, 3, 4, 5],
                "time": "08:00",
                "prompt": schedule["prompt"],
                "timeZone": "Asia/Singapore",
                "revision": p["revision"],
                "request_id": "cadence",
            },
        )
        p = await complete(lib)
        follower = Follower(store, lib.runtime, Materials(store))
        clock.advance_to(p["team"]["routine"]["due"] + 86400 * 14)
        await asyncio.gather(follower.poll(), follower.poll())
        q = await complete(lib)
        assert q["automatic"] == 1 and q["team"]["routine"]["due"] > clock.now()
        assert len(model.prompts) == 2 and schedule["prompt"][:10] in model.prompts[-1]
        await lib.act(
            q["id"],
            {
                "request_id": uuid4().hex,
                "action": "routine",
                "enabled": False,
                "revision": q["revision"],
            },
        )
        clock.advance_to(q["team"]["routine"]["due"] + 86400)
        await follower.poll()
        assert not await store.open_turns()


@pytest.mark.parametrize(
    "name", ["delegate", "save_page", "mark", "mcp_4_desk_github_read"]
)
def test_tool_selection_fails_closed_for_unoffered_names(name: str) -> None:
    with pytest.raises(InvalidPage):
        assist.parse_decision(
            json.dumps({"tools": [{"name": name, "arguments": {}}]}),
            {"mcp_4_desk_calculate"},
        )


@pytest.mark.parametrize("mode", ["answer", "page"])
async def test_team_usage_includes_mcp_and_page_writing(
    tmp_path: Path, mode: str
) -> None:
    async with SQLiteStore(tmp_path, Clock(1000)) as db:
        directory = await pages.initialize(db)
        lib = pages.library(directory, Review().write)
        reader, ledger = await reviewers(directory)
        await lib.act(
            None,
            {
                "request_id": "print",
                "goal": "印刷两本价格",
                "sources": [{"type": "text", "name": "价格", "text": "每本 41.50 元"}],
                "team": {
                    "lead": reader,
                    "helpers": [ledger],
                    "scope": {ledger: [0]},
                    "mode": mode,
                },
            },
        )
        p = await complete(lib)
        if mode == "answer":
            assert not p["edition"] and "小读的意见" in p["headline"]
            await lib.act(
                p["id"],
                {
                    "action": "make",
                    "text": "更新",
                    "revision": p["revision"],
                    "request_id": "make",
                },
            )
            p = await complete(lib)
        assert p["edition"] == 1 and "总计 83 元" in p["sections"][0]["rows"][0]["text"]
        assert any("41.5 × 2 = 83" in e["text"] for e in p["team"]["entries"])
        events = await db.events_after("pages", 0)
        models = [e.data["model"] for e in events if e.type == "model.called"]
        expected = ["model-ledger"] * 2
        if mode == "answer":
            expected += ["model-reader"] * 2
        assert models == [*expected, "script"]
        calls = len(models)
        assert p["usage"] == {"calls": calls, "input": calls * 24, "output": calls * 11}
        assert p["cost"] == round(calls * 0.0000204, 7)


@pytest.mark.parametrize("scope", [None, {}])
async def test_missing_grant_hides_even_a_guessed_source_number(
    tmp_path: Path, scope: dict[str, list[int]] | None
) -> None:
    model = Review()
    async with SQLiteStore(tmp_path, Clock(1000)) as store:
        directory = await pages.initialize(store)
        lib = pages.library(directory, model.write)
        reader, ledger = await reviewers(directory)
        team: Data = {"lead": reader, "helpers": [ledger], "mode": "answer"}
        if scope is not None:
            team["scope"] = scope
        await lib.act(
            None,
            {
                "request_id": "private",
                "goal": "核对报价",
                "sources": [
                    {"type": "text", "name": "内部成本", "text": "每本 41.50 元"}
                ],
                "team": team,
            },
        )
        await complete(lib)
        # Both try read_source(1) even if the list they received was empty.
        helpers = [p for p in model.prompts if '"你":"算盘"' in p]
        assert helpers
        assert all("mcp_4_desk_read_source" not in p for p in helpers)
        assert any(
            e.type == "turn.failed" and "没有授权" in e.data["error"]["message"]
            for e in await store.events_after("pages", 0)
        )
        assert all("内部成本" not in p and "每本 41.50 元" not in p for p in helpers)
        assert any('"你":"小读"' in p and "每本 41.50 元" in p for p in model.prompts)


async def test_scoped_helper_does_not_receive_full_context_when_asked_again(
    tmp_path: Path,
) -> None:
    review = Review()
    async with SQLiteStore(tmp_path, Clock(1000)) as db:
        directory = await pages.initialize(db)
        lib = pages.library(directory, review.write)
        reader, ledger = await reviewers(directory)
        await lib.act(
            None,
            {
                "request_id": "scope",
                "goal": "印刷两本价格",
                "sources": [
                    {"type": "text", "name": "机密附件", "text": "报销人的秘密姓名"},
                    {"type": "text", "name": "价格", "text": "每本 41.50 元"},
                ],
                "team": {
                    "lead": reader,
                    "helpers": [ledger],
                    "scope": {ledger: [1]},
                    "mode": "answer",
                },
            },
        )
        p = await complete(lib)
        allowed = p["sources"][1]["id"]
        assert p["team"]["scope"][ledger] == [allowed]
        lead = json.loads(review.prompts[-1].splitlines()[-1])["这次任务"]
        reply = next(r for r in lead["同一件事里最近的交流"] if r["name"] == "算盘")
        assert reply["答复中的材料编号"] == {"1": allowed}
        assert lead["本次可读的资料"][1]["id"] == allowed
        await lib.act(
            p["id"],
            {
                "action": "make",
                "text": "主笔私下补充",
                "revision": p["revision"],
                "request_id": "write",
            },
        )
        q = await complete(lib)
        await lib.act(
            p["id"],
            {
                "action": "ask",
                "bot": reader,
                "all": True,
                "text": "全队再算",
                "revision": q["revision"],
                "request_id": "all",
            },
        )
        after = await complete(lib)
        assert (
            after["edition"] == 1
            and review.sent.count("算盘") == 2
            and review.sent.count("小读") == 2
        )
        helpers = [p for p in review.prompts if '"你":"算盘"' in p]
        assert len(helpers) == 4 and "每本 41.50 元" in helpers[-1]
        assert "全队再算" in helpers[-1]
        assert "报销人的秘密姓名" in review.prompts[-1]
        for value in (
            "机密附件",
            "报销人的秘密姓名",
            "主笔私下补充",
            "小读的意见",
            "一本封面",
        ):
            assert not any(value in p for p in helpers)
        with pytest.raises(InvalidPage):
            await lib.act(
                p["id"],
                {
                    "action": "ask",
                    "bot": "dqx",
                    "text": "未在队中",
                    "revision": after["revision"],
                    "request_id": "no",
                },
            )


async def test_refinement_while_waiting_for_helper_starts_a_fresh_page_turn(
    tmp_path: Path,
) -> None:
    review = Review()
    async with SQLiteStore(tmp_path, Clock(1000)) as store:
        directory = await pages.initialize(store)
        lead, helper = await reviewers(directory)
        lib = pages.library(directory, review.write)
        await lib.act(
            None,
            {
                "request_id": "create",
                "goal": "核对报价",
                "team": {"lead": lead, "helpers": [helper], "mode": "page"},
            },
        )
        (turn,) = await store.open_turns()
        await lib.runtime._execute(turn)
        (project,) = (await lib.snapshot())["pages"]
        await lib.act(
            project["id"],
            {
                "request_id": "refine",
                "revision": project["revision"],
                "action": "refine",
                "text": "只列总价",
            },
        )
        updated = await complete(lib)
        assert updated["edition"] == 1
        assert "只列总价" in review.prompts[-1]
