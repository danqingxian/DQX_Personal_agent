"""Regressions at the boundary between a generated draft and its owner's choices."""

import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from dqx.app import outbox
from dqx.app.pages import compose, page
from dqx.app.pages.compose import Data, InvalidPage
from dqx.app.pages.follow import Follower
from dqx.app.pages.materials import Materials
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests import pages


def draft() -> Data:
    return {
        "title": "大阪行程",
        "summary": "请先确认抵达时间。",
        "sections": [
            {
                "id": "flight",
                "title": "选航班",
                "kind": "choice",
                "pick": "b",
                "rows": [
                    {"id": "a", "label": "清晨"},
                    {"id": "b", "label": "东云", "amount": 8720, "unit": "元"},
                    {"id": "c", "label": "樱桥", "amount": 7300, "unit": "元"},
                ],
            },
            {
                "id": "letter",
                "title": "给旅店的信",
                "kind": "draft",
                "rows": [
                    {"id": "greeting", "text": "您好。"},
                    {
                        "id": "arrival",
                        "label": "到店时间",
                        "text": "15 点到",
                        "when": {"a": "10 点到", "b": "15 点到", "c": "21 点到"},
                        "refs": [{"source": "notice", "quote": "前台营业到23点"}],
                    },
                    {"id": "thanks", "text": "谢谢。"},
                ],
            },
            {
                "id": "todo",
                "title": "出发前",
                "kind": "checklist",
                "rows": [
                    {"id": "pack", "text": "带护照"},
                    {"id": "check", "text": "确认房型"},
                ],
            },
        ],
    }


def update(state: Data, proposal: Data) -> None:
    parsed = compose.parse(json.dumps(proposal), state["sources"])
    page.merge(state, parsed)


@pytest.fixture
def trip() -> Data:
    state: Data = {
        "goal": "去大阪",
        "sources": [{"id": "notice", "text": "前台营业到23点。"}],
        "edits": {},
        "choices": {},
        "done": [],
        "removed": [],
    }
    update(state, draft())
    page.operate(state, {"action": "choose", "row": "c"})
    return state


def visible(state: Data, key: str) -> Data:
    return page.index(page.view(state))[key][1]


def test_renaming_the_group_does_not_move_arrival_or_change_the_bill(
    trip: Data,
) -> None:
    old = page.view(trip)
    incoming = draft()
    incoming["sections"][0]["id"] = "second"
    update(trip, incoming)
    assert trip["choices"] == {"second": "c"}
    assert visible(trip, "c")["selected"] and not visible(trip, "b")["selected"]
    assert visible(trip, "arrival")["dependsOn"] == "second"
    assert visible(trip, "arrival")["text"] == "21 点到"
    assert page.view(trip)["totals"] == [{"amount": 7300, "unit": "元"}]
    assert page.diff(old, page.view(trip)) == []

    page.operate(trip, {"action": "choose", "row": "b"})
    update(trip, draft())
    assert visible(trip, "arrival")["text"] == "15 点到"


@pytest.mark.parametrize("lost", ["missing", "ordinary", "ambiguous"])
def test_choice_cannot_disappear_or_become_ambiguous(trip: Data, lost: str) -> None:
    incoming = draft()
    flight, letter, _ = incoming["sections"]
    if lost == "ambiguous":
        other = {
            "id": "hotel",
            "kind": "choice",
            "title": "旅店",
            "rows": [{"id": "inn", "label": "东馆"}, {"id": "west", "label": "西馆"}],
        }
        update(trip, {**draft(), "sections": [*draft()["sections"], other]})
        page.operate(trip, {"action": "choose", "row": "west"})
        flight["rows"].extend(other["rows"])
        letter["rows"][1]["when"].update(inn="东馆", west="西馆")
    else:
        option = flight["rows"].pop()
        del letter["rows"][1]["when"]["c"]
        if lost == "ordinary":
            letter["rows"].append(option)
    old = deepcopy(trip)
    with pytest.raises(InvalidPage, match="选"):
        update(trip, incoming)
    assert trip == old


def test_amount_and_unit_are_visible_changes_even_without_new_prose(trip: Data) -> None:
    incoming = draft()
    for new_amount, unit in [(10000, "元"), (10000, "日元"), (0, "日元")]:
        old = page.view(trip)
        incoming["sections"][0]["rows"][2].update(amount=new_amount, unit=unit)
        update(trip, incoming)
        (change,) = page.diff(old, page.view(trip))
        assert change["id"] == "c" and change["kind"] == "changed"
        assert str(new_amount) in change["after"] and unit in change["after"]
        assert change["before"] != change["after"]
        assert page.view(trip)["totals"] == [{"amount": new_amount, "unit": unit}]

    old = page.view(trip)
    incoming["sections"][0]["rows"][2]["amount"] = 0.0
    update(trip, incoming)
    assert page.diff(old, page.view(trip)) == []


def test_titles_summary_and_citation_changes_have_unique_addresses(trip: Data) -> None:
    old = page.view(trip)
    incoming = draft()
    incoming.update(title="大阪五天", summary="请先核对护照。")
    incoming["sections"][1]["title"] = "入住询问"
    incoming["sections"][1]["rows"][1]["refs"] = []
    update(trip, incoming)
    changes = page.diff(old, page.view(trip))
    assert {c["id"] for c in changes} == {
        "@title",
        "@summary",
        "@section:letter",
        "arrival",
    }
    assert len(changes) == 4 and all(c["before"] != c["after"] for c in changes)


def test_manual_letter_survives_changes_of_option_until_owner_accepts(
    trip: Data,
) -> None:
    page.operate(
        trip,
        {"action": "edit", "row": "arrival", "label": "晚到", "text": "能否晚到？"},
    )
    page.operate(trip, {"action": "edit", "row": "arrival", "text": "请问如何取钥匙？"})
    mine = visible(trip, "arrival")
    assert mine["label"] == "晚到" and mine["locked"]
    assert mine["refs"] == [] and "suggestion" not in mine
    old = page.view(trip)
    page.operate(trip, {"action": "choose", "row": "a"})
    proposed = visible(trip, "arrival")
    assert proposed["text"] == mine["text"] and "10 点到" in proposed["suggestion"]
    assert any(
        c["id"] == "arrival" and c["kind"] == "conflict"
        for c in page.diff(old, page.view(trip))
    )

    page.operate(trip, {"action": "keep", "row": "arrival"})
    update(trip, draft())
    assert "suggestion" not in visible(trip, "arrival")
    incoming = draft()
    incoming["sections"][1]["rows"][1]["label"] = "办理入住"
    update(trip, incoming)
    assert "办理入住" in visible(trip, "arrival")["suggestion"]
    page.operate(trip, {"action": "accept", "row": "arrival"})
    accepted = visible(trip, "arrival")
    assert (accepted["label"], accepted["text"]) == ("办理入住", "10 点到")
    assert accepted["refs"] and not accepted["locked"]


def test_protected_price_requires_acceptance_before_the_total_changes(
    trip: Data,
) -> None:
    page.operate(trip, {"action": "edit", "row": "c", "text": "不超过 7500 元"})
    incoming = draft()
    old = page.view(trip)
    incoming["sections"][0]["rows"][2].update(amount=10000, unit="日元", tag="特价")
    update(trip, incoming)
    assert page.view(trip)["totals"] == [{"amount": 7300, "unit": "元"}]
    (change,) = page.diff(old, page.view(trip))
    assert change["kind"] == "conflict" and "10000" in change["after"]
    page.operate(trip, {"action": "keep", "row": "c"})
    assert "suggestion" not in visible(trip, "c")
    update(trip, incoming)
    assert "suggestion" not in visible(trip, "c")
    page.operate(trip, {"action": "unlock", "row": "c"})
    assert visible(trip, "c")["tag"] == "特价"
    assert page.view(trip)["totals"] == [{"amount": 10000, "unit": "日元"}]


def test_omitted_handwriting_keeps_its_position_and_active_variant(trip: Data) -> None:
    page.operate(trip, {"action": "edit", "row": "arrival", "text": "会晚到，请留房。"})
    page.operate(trip, {"action": "toggle", "row": "pack"})
    page.operate(trip, {"action": "add", "section": "todo", "text": "带雨伞"})
    incoming = draft()
    _, letter, todo = incoming["sections"]
    letter["id"] = "mail"
    letter["rows"].pop(1)
    todo["rows"].pop(0)
    update(trip, incoming)
    _, mail, tasks = page.view(trip)["sections"]
    assert [r["id"] for r in mail["rows"]] == ["greeting", "arrival", "thanks"]
    assert "suggestion" not in visible(trip, "arrival")
    assert [r["text"] for r in tasks["rows"]] == ["带护照", "确认房型", "带雨伞"]
    assert visible(trip, "pack")["done"]
    page.operate(trip, {"action": "unlock", "row": "arrival"})
    assert visible(trip, "arrival")["text"] == "21 点到"
    assert not visible(trip, "arrival")["refs"]
    page.operate(trip, {"action": "choose", "row": "b"})
    assert visible(trip, "arrival")["text"] == "15 点到"


def test_invalid_edit_leaves_existing_handwriting_intact(trip: Data) -> None:
    page.operate(trip, {"action": "edit", "row": "arrival", "text": "请留房。"})
    old = deepcopy(trip)
    with pytest.raises(InvalidPage):
        page.operate(
            trip, {"action": "edit", "row": "arrival", "label": "", "text": " "}
        )
    assert trip == old


def test_removed_rows_cannot_reappear_as_options(trip: Data) -> None:
    page.operate(trip, {"action": "remove", "row": "pack"})
    update(trip, draft())
    assert "pack" not in page.index(page.view(trip))
    incoming = draft()
    flight, letter, todo = incoming["sections"]
    flight["rows"].insert(0, todo["rows"].pop(0))
    letter["rows"][1]["when"]["pack"] = "12 点到"
    old = deepcopy(trip)
    with pytest.raises(InvalidPage):
        update(trip, incoming)
    assert trip == old


async def test_line_watch_notifies_on_crossing_without_a_model_turn(
    tmp_path: Path,
) -> None:
    clock = Clock(100)
    async with SQLiteStore(tmp_path, clock) as store:
        library = pages.library(await pages.initialize(store), str)
        runtime = library.runtime
        files = Materials(store)
        follower = Follower(store, runtime, files)
        source = await pages.upload(store, "prices.txt", "票价 120 元")
        request = {
            "request_id": "watch",
            "goal": "票价不超过 100 元时提醒",
            "rule": {"needle": "票价", "kind": "lte", "threshold": "100"},
            "watch": True,
            "sources": [source],
        }
        sample = {"source": await files.preview(source), "at": clock.now()}
        receipt = await library.act(None, request, sample=sample)
        for amount in (90, 80):
            (current,) = (await library.snapshot())["pages"]
            await pages.replace(store, source, f"票价 {amount} 元")
            clock.advance_to(current["due"])
            await follower.poll()

        (updated,) = (await library.snapshot())["pages"]
        assert updated["observer"]["readings"][0]["value"] == "80"
        events = await store.events_after("pages", 0)
        assert not any(e.type == "turn.queued" for e in events)
        assert [e.data["id"] for e in events if e.type == "page.notice"] == [
            receipt["id"]
        ]


async def test_the_first_version_and_a_new_price_are_news_and_nothing_else(
    tmp_path: Path,
) -> None:
    """Real file polling, turn execution and SQLite publication. No desktop or model."""
    proposal = draft()

    class FixtureWriter:
        def write(self, prompt: str) -> str:
            return json.dumps(proposal)

    clock = Clock(100)
    async with SQLiteStore(tmp_path, clock) as store:
        files = Materials(store)
        library = pages.library(await pages.initialize(store), FixtureWriter().write)
        runtime = library.runtime
        source = await pages.upload(store, "prices.txt", "樱桥 7300 元")
        follower = Follower(store, runtime, files)

        async def publish() -> Data:
            (queued,) = (await store.snapshot("pages")).turns
            await runtime._execute(queued)
            (project,) = (await library.snapshot())["pages"]
            return project

        async def act(current: Data, **fields: object) -> Data:
            request = {"request_id": uuid4().hex, "revision": current["revision"]}
            await library.act(current["id"], request | fields)
            (project,) = (await library.snapshot())["pages"]
            return project

        async def poll(previous: Data, text: str) -> Data:
            await pages.replace(store, source, text)
            clock.advance_to(previous["due"])
            await follower.poll()
            return await publish()

        await library.act(
            None,
            {
                "request_id": "start",
                "goal": "跟进票价",
                "watch": True,
                "sources": [source],
            },
        )
        first = await publish()
        assert first["unread"]
        seen = await act(first, action="seen")
        assert not seen["unread"]

        # The owner's own choice is no news. What it moved elsewhere is.
        chosen = await act(seen, action="choose", row="c")
        (moved,) = chosen["changes"]
        assert moved["id"] == "arrival" and not chosen["unread"]
        ticked = await act(chosen, action="toggle", row="pack")
        assert ticked["changes"] == []
        added = await act(ticked, action="add", section="todo", text="订接机")
        assert added["changes"] == [] and not added["unread"]
        flight, letter, _ = proposal["sections"]
        flight["id"] = "second"
        unchanged = await poll(first, "重新报价，樱桥仍为 7300 元")
        assert not unchanged["unread"] and unchanged["changes"] == []
        assert page.index(unchanged)["arrival"][1]["text"] == "21 点到"

        flight["rows"][2]["amount"] = 10000
        changed = await poll(unchanged, "樱桥 10000 元")
        (change,) = changed["changes"]
        assert changed["unread"] and change["id"] == "c"
        assert "10000" in change["after"]

        flight["rows"].pop()
        del letter["rows"][1]["when"]["c"]
        rejected = await poll(changed, "不再提供樱桥报价")
        assert rejected["status"] == "error" and "选" in rejected["error"]
        assert rejected["revision"] == changed["revision"]
        assert rejected["totals"] == [{"amount": 10000, "unit": "元"}]
        assert rejected["sources"] == changed["sources"]
        assert await outbox.drain(store) == 2
        assert await outbox.drain(store) == 0
        notices = [
            e.data
            for e in await store.events_after("pages", 0)
            if e.type == "notify.delivered"
        ]
        assert [n["item"] for n in notices] == [changed["id"]] * 2
        assert (
            notices[0]["title"] == "页面有更新"
            and notices[0]["summary"] == "打开 DQX 查看变化。"
        )


def test_renumbering_sections_cannot_move_a_handwritten_paragraph_into_tasks(
    trip: Data,
) -> None:
    page.operate(trip, {"action": "edit", "row": "arrival", "text": "麻烦留房。"})
    old = page.view(trip)
    incoming = draft()
    _, letter, todo = incoming["sections"]
    letter["id"], todo["id"] = todo["id"], letter["id"]
    letter["rows"].pop(1)
    update(trip, incoming)
    section, row = page.index(page.view(trip))["arrival"]
    assert section["title"] == "给旅店的信" and row["text"] == "麻烦留房。"
    assert page.diff(old, page.view(trip)) == []


def test_link_changes_are_visible_even_when_both_groups_have_one_title(
    trip: Data,
) -> None:
    incoming = draft()
    incoming["sections"].append(
        {
            "id": "return",
            "title": "选航班",
            "kind": "choice",
            "rows": [{"id": "x", "label": "东航"}, {"id": "y", "label": "西航"}],
        }
    )
    update(trip, incoming)
    old = page.view(trip)
    incoming["sections"][1]["rows"][1]["when"] = {"x": "21 点到", "y": "20 点到"}
    update(trip, incoming)
    (change,) = page.diff(old, page.view(trip))
    assert change["id"] == "arrival" and change["before"] != change["after"]


def test_a_missing_rule_cannot_revert_the_saved_text_to_the_default(trip: Data) -> None:
    page.operate(trip, {"action": "edit", "row": "arrival", "text": "手写时间"})
    incoming = draft()
    old = page.view(trip)
    flight, letter, _ = incoming["sections"]
    flight["rows"].pop(0)
    letter["rows"].pop(1)
    update(trip, incoming)
    assert "dependsOn" not in visible(trip, "arrival")
    assert "arrival" not in visible(trip, "c")["affects"]
    assert any(c["id"] == "arrival" for c in page.diff(old, page.view(trip)))
    page.operate(trip, {"action": "unlock", "row": "arrival"})
    assert visible(trip, "arrival")["text"] == "21 点到"


def test_moving_a_draft_paragraph_to_its_label_changes_the_exported_letter(
    trip: Data,
) -> None:
    incoming = draft()
    old = page.view(trip)
    incoming["sections"][1]["rows"][0].update(label="您好。", text="")
    update(trip, incoming)
    (change,) = page.diff(old, page.view(trip))
    assert change["id"] == "greeting" and change["before"] != change["after"]


def test_a_new_paragraph_does_not_mark_every_subsequent_line_as_moved(
    trip: Data,
) -> None:
    incoming = draft()
    rows = incoming["sections"][1]["rows"]
    old = page.view(trip)
    rows.insert(1, {"id": "dates", "text": "打算周五入住。"})
    update(trip, incoming)
    (change,) = page.diff(old, page.view(trip))
    assert change["id"] == "dates" and change["kind"] == "added"
    old = page.view(trip)
    rows[1], rows[2] = rows[2], rows[1]
    update(trip, incoming)
    assert {c["id"] for c in page.diff(old, page.view(trip))} == {"arrival", "dates"}


@pytest.mark.parametrize("amount", [True, "10000", -1, float("nan"), float("inf")])
def test_malformed_price_cannot_silently_zero_the_total(
    trip: Data, amount: object
) -> None:
    incoming = draft()
    incoming["sections"][0]["rows"][2]["amount"] = amount
    with pytest.raises(InvalidPage):
        update(trip, incoming)
    assert page.view(trip)["totals"] == [{"amount": 7300, "unit": "元"}]


def test_a_locked_offer_explicitly_warns_before_losing_its_price(trip: Data) -> None:
    page.operate(trip, {"action": "edit", "row": "c", "text": "按 7300 元做预算"})
    incoming = draft()
    offer = incoming["sections"][0]["rows"][2]
    del offer["amount"], offer["unit"]
    offer["text"] = "等待重新报价"
    update(trip, incoming)
    assert "金额" in visible(trip, "c")["suggestion"]
    assert page.view(trip)["totals"] == [{"amount": 7300, "unit": "元"}]
    page.operate(trip, {"action": "accept", "row": "c"})
    assert page.view(trip)["totals"] == []


def test_a_retained_task_keeps_its_deadline(trip: Data) -> None:
    incoming = draft()
    incoming["sections"][2]["rows"][0]["tag"] = "周五前"
    update(trip, incoming)
    page.operate(trip, {"action": "toggle", "row": "pack"})
    incoming["sections"].pop()
    update(trip, incoming)
    assert visible(trip, "pack")["tag"] == "周五前"
    assert visible(trip, "pack")["done"]


def test_a_new_section_may_reuse_the_old_group_id_without_losing_the_pick(
    trip: Data,
) -> None:
    old = page.view(trip)
    incoming = draft()
    incoming["sections"][0]["id"] = "moved"
    incoming["sections"].append(
        {
            "id": "flight",
            "kind": "note",
            "title": "候机",
            "rows": [{"id": "waiting", "text": "留出候机时间"}],
        }
    )
    update(trip, incoming)
    assert visible(trip, "c")["selected"]
    (change,) = page.diff(old, page.view(trip))
    assert (change["id"], change["kind"]) == ("waiting", "added")


def test_a_checked_item_can_move_between_same_named_lists(trip: Data) -> None:
    incoming = draft()
    incoming["sections"].append(
        {
            "id": "later",
            "title": "出发前",
            "kind": "checklist",
            "rows": [{"id": "bag", "text": "查行李重量"}],
        }
    )
    update(trip, incoming)
    page.operate(trip, {"action": "toggle", "row": "pack"})
    old = page.view(trip)
    _, _, first, second = incoming["sections"]
    second["rows"].append(first["rows"].pop(0))
    update(trip, incoming)
    assert visible(trip, "pack")["done"]
    (change,) = page.diff(old, page.view(trip))
    assert change["id"] == "pack" and change["before"] != change["after"]


def test_small_slips_are_put_right_without_moving_the_owners_choice(
    trip: Data,
) -> None:
    incoming = draft()
    flight, letter, todo = incoming["sections"]
    flight["pick"] = "flight_b"
    flight["rows"][0]["unit"] = "元"  # A unit with no price yet.
    letter["rows"][0]["id"] = "c"  # An option's id, used again for another row.
    todo["id"] = "arrival"
    update(trip, incoming)
    assert visible(trip, "c")["selected"] and "amount" not in visible(trip, "a")
    assert visible(trip, "c_2")["text"] == "您好。"
    assert [s["title"] for s in page.view(trip)["sections"]][-1] == "出发前"
    page.operate(trip, {"action": "choose", "row": "a"})
    assert visible(trip, "arrival")["text"] == "10 点到"


def test_a_partial_rule_leaves_the_current_letter_usable(trip: Data) -> None:
    incoming = draft()
    del incoming["sections"][1]["rows"][1]["when"]["c"]
    with pytest.raises(InvalidPage):
        update(trip, incoming)
    page.operate(trip, {"action": "choose", "row": "a"})
    assert visible(trip, "arrival")["text"] == "10 点到"


def test_switching_or_locking_an_address_cannot_silently_reuse_an_old_letter(
    trip: Data,
) -> None:
    def reasons() -> str:
        letter = page.view(trip)["sections"][1]
        return "".join(letter.get("attention", []))

    assert not reasons()
    page.operate(
        trip, {"action": "edit", "row": "arrival", "text": "樱桥旅馆，21点到。"}
    )
    page.operate(trip, {"action": "choose", "row": "b"})
    assert "樱桥" in reasons() and "东云" in reasons()
    assert visible(trip, "arrival")["text"] == "樱桥旅馆，21点到。"
    page.operate(
        trip, {"action": "edit", "row": "arrival", "text": "东云旅馆，15点到。"}
    )
    assert not reasons()
    page.operate(trip, {"action": "choose", "row": "c"})
    assert "东云" in reasons()


async def test_oversized_prompt_stops_before_writing_or_replacing_the_page(
    tmp_path: Path,
) -> None:
    class FixtureWriter:
        calls = 0

        def write(self, prompt: str) -> str:
            self.calls += 1
            return json.dumps(draft())

    clock = Clock(100)
    writer = FixtureWriter()
    async with SQLiteStore(tmp_path, clock) as store:
        files = Materials(store)
        library = pages.library(await pages.initialize(store), writer.write)
        runtime = library.runtime
        sources = [
            await pages.upload(store, f"prices-{i}.txt", "樱桥 7300 元")
            for i in range(6)
        ]
        await library.act(
            None,
            {
                "request_id": "start",
                "goal": "跟进票价",
                "watch": True,
                "sources": sources,
            },
        )
        (queued,) = (await store.snapshot("pages")).turns
        await runtime._execute(queued)
        (first,) = (await library.snapshot())["pages"]
        for source in sources:
            await pages.replace(store, source, "樱桥新的票价" * 2600)
        clock.advance_to(first["due"])
        await Follower(store, runtime, files).poll()
        (queued,) = (await store.snapshot("pages")).turns
        await runtime._execute(queued)
        (after,) = (await library.snapshot())["pages"]
        assert writer.calls == 1 and "输入太长" in after["error"]
        assert (
            first["revision"] == after["revision"]
            and first["sources"] == after["sources"]
        )
