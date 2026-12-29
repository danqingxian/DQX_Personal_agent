"""The worksheet, draft and checkboxes must describe the same transfers."""

import base64
import json
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import load_workbook

from dqx.app import items
from dqx.app.pages import page, split
from dqx.app.pages.compose import Data, InvalidPage
from dqx.app.pages.materials import additions
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests import pages

PLAN = {
    "name": "球友",
    "weight": "到场小时",
    "cashier": "小雨",
    "unit": "新币",
    "expenses": ["垫付场租", "垫付球费"],
    "payments": ["已转给小雨"],
}


CLUB = """\
球友,到场小时,垫付场租,垫付球费,已转给小雨,备注
小雨,2,72,0,0,群主
阿森,2,0,27,0,买球
小北,1,0,0,0,只打第一小时
圆子,2,0,0,20,已转预付款
老高,2,0,0,0,
小柯,0,0,0,15,请假退全款
"""


def state() -> Data:
    source = CLUB
    return {
        "sources": additions([{"name": "club.csv", "type": "text", "text": source}]),
        "goal": "大家跟小雨按小时 AA 结算，单位新币。",
        "requests": [],
        "choices": {},
        "removed": [],
        "done": [],
        "edits": {},
    }


def publish(s: Data) -> None:
    sheet = split.find(s, s["sources"])
    assert sheet
    answer = json.dumps(
        PLAN | {"total": 77, "headline": "小雨再收27", "title": "社团分账"}
    )
    page.merge(s, split.render(sheet, answer, s, s["sources"]))


def test_original_badminton_pool_matches_ledger_and_export_without_model_amounts() -> (
    None
):
    s = state()
    publish(s)
    rendered = page.view(s)
    result = rendered["split"]
    assert result["collect"] == 3500 and result["refund"] == 2000
    rows = result["rows"]
    assert sum(p["share"] for p in rows) == 9900
    assert [p["balance"] for p in rows] == [-1500, -500, 1100, 200, 2200, -1500]
    text = page.index(rendered)["message"][1]["text"]
    assert "小雨 → 阿森 5新币" in text and "圆子 → 小雨 2新币" in text
    assert "小北 → 小雨 11新币" in text
    page.operate(s, {"action": "toggle", "row": rows[2]["task"]})
    assert "小北" not in page.index(page.view(s))["message"][1]["text"]
    item = {"revision": 3, "state": s}
    with pytest.raises(items.Conflict):
        split.workbook(item, {"revision": 2})
    result = split.workbook(item, {"revision": 3})
    book = load_workbook(BytesIO(base64.b64decode(result["base64"])))
    tab = book["分摊明细"]
    assert tab["E8"].value == 99 and tab["E8"].data_type == "n"
    assert tab["F8"].value == 35 and tab["G8"].value == 20
    assert tab["I8"].value == 24 and tab["J8"].value == 20
    assert tab["I4"].value == 0
    assert tab["K4"].value == "已核对"


def test_repriced_checked_row_requires_confirming_real_cash_before_reminding() -> None:
    s = state()
    publish(s)
    old = page.view(s)["split"]["rows"][2]["task"]
    page.operate(s, {"action": "toggle", "row": old})
    source = s["sources"][0]
    s["sources"] = additions(
        [
            {
                "name": source["name"],
                "type": "text",
                "text": source["text"].replace(",27,", ",36,"),
            }
        ]
    )
    publish(s)
    latest = page.view(s)
    new = latest["split"]["rows"][2]["task"]
    assert new != old and not page.index(latest)[new][1]["done"]
    assert "小北" in "".join(latest["split"]["warnings"])
    assert "小北 → 小雨 12" not in page.index(latest)["message"][1]["text"]
    s["sources"] = additions(
        [
            {
                "name": source["name"],
                "type": "text",
                "text": s["sources"][0]["text"].replace(
                    "小北,1,0,0,0,", "小北,1,0,0,11,"
                ),
            }
        ]
    )
    with pytest.raises(InvalidPage):
        page.operate(s, {"action": "reconcile"})
    publish(s)
    assert page.view(s)["split"]["review"] == ["小北"]
    assert page.index(page.view(s))["message"][1]["tag"] == "暂缓催收"
    page.operate(s, {"action": "reconcile"})
    assert not page.view(s)["split"]["warnings"]
    assert "小北 → 小雨 1新币" in page.index(page.view(s))["message"][1]["text"]
    with pytest.raises(InvalidPage):
        page.operate(s, {"action": "reconcile"})


async def test_stop_to_ask_for_a_missing_fact_then_resume_the_same_sheet(
    tmp_path: Path,
) -> None:
    prompts: list[str] = []

    class Writer:
        def write(self, prompt: str) -> str:
            prompts.append(prompt)
            return json.dumps(
                PLAN if len(prompts) > 1 else {"clarify": "由谁统一收退？"}
            )

    async with SQLiteStore(tmp_path, Clock(100)) as store:
        library = pages.library(await pages.initialize(store), Writer().write)
        runtime = library.runtime

        async def settle() -> Data:
            turn = (await store.snapshot("pages")).turns[-1]
            await runtime._execute(turn)
            (item,) = (await library.snapshot())["pages"]
            return item

        await library.act(
            None,
            {
                "request_id": "first",
                "goal": "按小时 AA 分摊，单位新币",
                "watch": False,
                "sources": [
                    {
                        "type": "text",
                        "name": "practice.csv",
                        "text": state()["sources"][0]["text"],
                    }
                ],
            },
        )
        paused = await settle()
        assert (
            len(prompts) == 1
            and paused["status"] == "error"
            and "收退" in paused["error"]
        )
        await library.act(
            paused["id"],
            {
                "action": "refine",
                "revision": paused["revision"],
                "request_id": "second",
                "text": "这次统一交给小雨",
            },
        )
        ready = await settle()
        assert "这次统一交给小雨" in prompts[-1]
        assert ready["id"] == paused["id"] and ready["split"]["collect"] == 3500


def test_household_rounding_respects_the_named_person_who_takes_the_difference() -> (
    None
):
    s = state()
    s["goal"] = (
        "我是青禾。车费按乘车人数 AA，单位新币。各家应摊四舍五入到分，差的那一分钱由我补或扣。"
    )
    s["sources"] = additions(
        [
            {
                "type": "text",
                "name": "car.csv",
                "text": "同伴,乘车人数,垫付车费,已转给青禾\n青禾,1,63.80,0\n阿布,2,0,12.30\n小九,1,36.20,0\n阿梨,3,0,45.00\n点点,0,0,10.00",
            }
        ]
    )
    sheet = split.find(s, s["sources"])
    assert sheet
    plan = {
        "name": "同伴",
        "weight": "乘车人数",
        "cashier": "青禾",
        "unit": "新币",
        "expenses": ["垫付车费"],
        "payments": ["已转给青禾"],
    }
    ledger = split.calculate(sheet, plan, s["goal"])
    assert [r["share"] for r in ledger["rows"]] == [1428, 2857, 1429, 4286, 0]
    assert ledger["rows"][2]["balance"] == -2191
    assert sum(r["balance"] for r in ledger["rows"]) == 0
    assert "青禾" in ledger["warnings"][0]
    with pytest.raises(InvalidPage):
        split.calculate(sheet, plan, s["goal"].replace("由我", "由小九"))
    with pytest.raises(InvalidPage):
        split.calculate(sheet, plan | {"weight": ""}, s["goal"])


def test_expense_columns_and_units_cannot_be_silently_reinterpreted() -> None:
    s = state()
    sheet = split.find(s, s["sources"])
    assert sheet
    for bad in (
        {"expenses": ["垫付球费"]},
        {"expenses": ["垫付球费", "已转给小雨"], "payments": ["垫付场租"]},
        {"cashier": "阿森"},
        {"name": "坏列"},
        {"weight": ""},
        {"unit": "美元"},
    ):
        with pytest.raises(InvalidPage):
            split.calculate(sheet, PLAN | bad, s["goal"])


def test_odd_cents_and_spreadsheet_names_are_data() -> None:
    s = state()
    s["goal"] = "我叫安，三人平均分摊 217 元，垫付已列。"
    s["sources"] = additions(
        [
            {
                "type": "text",
                "name": "野餐",
                "text": "姓名\t已垫付\n安\t217\n=1+1\t0\n文\t0",
            }
        ]
    )
    sheet = split.find(s, s["sources"])
    assert sheet
    plan = {
        "name": "姓名",
        "expenses": ["已垫付"],
        "cashier": "安",
        "weight": "",
        "unit": "元",
    }
    page.merge(s, split.render(sheet, json.dumps(plan), s, s["sources"]))
    assert [p["share"] for p in page.view(s)["split"]["rows"]] == [7234, 7233, 7233]
    contents = split.workbook({"state": s, "revision": 1}, {"revision": 1})
    cell = load_workbook(BytesIO(base64.b64decode(contents["base64"])))["分摊明细"][
        "A3"
    ]
    assert cell.value == "=1+1" and cell.data_type == "s"
