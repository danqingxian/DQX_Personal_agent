"""Reproduce wrong claims found when chat was turned into an editable page."""

import json

import pytest

from dqx.app.pages import receipts
from dqx.app.pages.compose import Data, InvalidPage, parse

SOURCES = [
    {
        "id": "ride",
        "digest": "night",
        "text": "19:15 出发，21:00 停止进场。小巴 30 元/人，约车 4 人共 216 元。都未付款。",
    }
]
CHECKS = [
    "推算时间 · 19:15 + 45 分钟 + 65 分钟 = 21:05",
    "推算时间 · 19:15 + 85 分钟 = 20:40",
    "核算 · 216 ÷ 4 = 54",
    "核算 · 54 − 30 = 24",
]


def ride() -> Data:
    raw = {
        "title": "摄影团",
        "summary": "小巴 21:05 到，赶不上 21:00 进场。约车 20:40 就能到。",
        "headline": "每人多花 24 元能准时。",
        "sections": [
            {
                "title": "人均票价",
                "kind": "choice",
                "id": "route",
                "pick": "car",
                "rows": [
                    {
                        "id": "car",
                        "label": "约车",
                        "text": "4 人共 216 元，人均 54 元。",
                        "amount": 54,
                        "unit": "元",
                    },
                    {
                        "id": "bus",
                        "label": "小巴",
                        "text": "普通小巴 30 元/人",
                        "amount": 30,
                        "unit": "元",
                    },
                ],
            }
        ],
    }
    return parse(json.dumps(raw), SOURCES)


def test_one_wrong_guess_and_two_different_price_bases_do_not_make_a_valid_page() -> (
    None
):
    doc = ride()
    state = {"goal": "选一条能赶上的路线。"}
    doc["headline"] = "小巴 21：10 到。"
    car = doc["sections"][0]["rows"][0]
    car["amount"] = 216
    with pytest.raises(InvalidPage, match=r"21:10.*总价和单价"):
        receipts.verify(doc, state, SOURCES, CHECKS)
    doc["headline"] = "小巴 21:05 到。"
    with pytest.raises(InvalidPage, match="总价和单价"):
        receipts.verify(doc, state, SOURCES, CHECKS)
    car["amount"] = 54
    receipts.verify(doc, state, SOURCES, CHECKS)


def test_new_attachment_does_not_retroactively_verify_changed_sources() -> None:
    signature = receipts.basis(SOURCES)
    bad = {"kind": "bot", "text": "推算时间 · 21:10", "basis": signature}
    event = {"kind": "tool", "text": CHECKS[0], "basis": signature}
    history = [bad, event, event]
    page = {"basis": signature, "checks": CHECKS}
    more = [*SOURCES, {"id": "fix", "digest": "return"}]
    assert receipts.recent(history, SOURCES) == [CHECKS[0]]
    assert not receipts.recent(history, more)
    assert receipts.display(page, more) == {"checks": CHECKS, "extraSources": 1}
    for changed in (more[1:], [SOURCES[0] | {"digest": "day"}]):
        assert not receipts.display(page, changed)
        assert not receipts.recent(history, changed)


@pytest.mark.parametrize(
    "invented",
    ["已提前和酒店联系", "已经付款", "已为你预订", "予約しました", "We booked"],
)
def test_hidden_alternatives_must_not_invent_external_actions(invented: str) -> None:
    doc = ride()
    row = doc["sections"][0]["rows"][1]
    row["when"] = {"night": invented}
    with pytest.raises(InvalidPage, match="原文证据"):
        receipts.verify(doc, {"goal": "看看交通"}, SOURCES, CHECKS)


def test_an_instruction_or_an_unanswered_question_is_not_a_receipt() -> None:
    assert not receipts.unsupported("请确认是否已经付款。如已付款，保留凭证。", "")
    assert not receipts.unsupported("车队已收到钱，我已付款。", "我已付款。")
    assert receipts.unsupported("已经付款", "尚未付款")


def test_rewrite_keeps_owner_edits_without_reinjecting_old_receipts() -> None:
    from dqx.app.pages.compose import prompt

    page = ride() | {"checks": ["OUTDATED"], "basis": receipts.basis(SOURCES)}
    inputs = {
        "page": page,
        "goal": "算费用",
        "edits": {"cost": "保留我的修改"},
        "collaboration": {"本次材料的计算回执": ["CURRENT"]},
    }
    changed = [SOURCES[0] | {"digest": "day", "name": "报价单"}]
    request = prompt(inputs, changed, "refresh", "2026-12-16")
    assert "OUTDATED" not in request and receipts.basis(SOURCES) not in request
    assert "CURRENT" in request and "保留我的修改" in request
    assert page["checks"] == ["OUTDATED"]
