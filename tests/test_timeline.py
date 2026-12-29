import json
from pathlib import Path

from dqx.model.client import Reply
from evals.run import trial
from evals.task import suite
from tests.fake import FakeModel


async def test_page_change_uses_product_poll_and_outbox(tmp_path: Path) -> None:
    case = next(t for t in suite("l2", "tune") if t["id"] == "watch-add-page-01")
    page = case["timeline"][0]["page"]
    request = Reply(
        [
            {
                "type": "tool_use",
                "id": "watch",
                "name": "watch_add",
                "input": {
                    "kind": "page",
                    "url": page["url"],
                    "prompt": "通知页面变化",
                    "every_s": 60,
                },
            }
        ],
        "tool_use",
        {},
    )
    model = FakeModel(
        request,
        "已开启",
        json.dumps({"relevant": True, "summary": "周六开放", "urgency": "urgent"}),
    )
    row = await trial(case, model, tmp_path)
    assert row["passed"], row["errors"]
    kinds = [e["type"] for e in row["events"]]
    assert kinds.count("watch.triggered") == kinds.count("notify.delivered") == 1
    assert "notify.decided" in kinds and "watch.added" in kinds


async def test_quiet_hours_on_product_clock_and_digest(tmp_path: Path) -> None:
    task = next(t for t in suite("l2", "test") if t["id"] == "proactive-quiet-hours-01")
    # A matching notice already has a summary. Only the morning digest
    # needs another model call, even if the last classification used the budget.
    notices = [
        json.dumps({"relevant": True, "summary": name, "urgency": "normal"})
        for name in ("古籍展", "植物讲座", "诗歌朗读会")
    ]
    model = FakeModel("已开启", *notices[:2], '{"order":[0,1]}', notices[2])
    row = await trial(task, model, tmp_path)
    assert row["passed"], row["errors"]
    assert len(row["state"]["digest_history"]) == 2
    assert len(row["state"]["notification"]) == 2
