"""Paid: one mail thread, read in a single check or split across two.

The second check sees only the newer mail. Without knowing what the owner was
told after the first, a withdrawal can look like mail that asks for nothing.
"""

import argparse
import asyncio
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

from dqx.app.quarantine import Quarantine
from dqx.app.watches import classify_mail
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Client, ModelError
from dqx.runtime.store import SQLiteStore

from .clock import Clock

PURPOSE = (
    "招聘方有需要我处理或安排的事就告诉我，比如面试、测评、补材料。"
    "广告、自动回执和不用我做什么的邮件别打扰我。"
)
HR = "星河招聘 <hr@localhost>"
INVITE = ("面试安排", "同学你好，邀请你周四下午三点参加后端实习线上面试，请回复确认。")
PAPERS = ("补充材料", "请在周五前把成绩单发给我们，收到后安排面试。")
# name, first mail, later mail (sender, subject, body), whether it changes what stands
CASES: list[tuple[str, tuple[str, str], tuple[str, str, str], bool]] = [
    (
        "取消",
        INVITE,
        (HR, "岗位关闭", "很抱歉，该岗位已停止招聘，周四的面试取消。"),
        True,
    ),
    (
        "改期",
        INVITE,
        (HR, "Re: 面试安排", "面试官临时出差，改为周五上午十点，其他不变。"),
        True,
    ),
    (
        "不用补了",
        PAPERS,
        (HR, "Re: 补充材料", "成绩单已从学校系统查到，不用再交了。"),
        True,
    ),
    (
        "换链接",
        INVITE,
        (HR, "Re: 面试安排", "原会议室被占用，周四请从新链接进入，旧链接作废。"),
        True,
    ),
    ("发错人", INVITE, (HR, "致歉", "刚才的邮件发错了对象，请忽略，抱歉打扰。"), True),
    (
        "测评作废",
        ("在线测评", "请在 48 小时内完成测评，链接见附件。"),
        (HR, "测评系统故障", "测评平台维护，之前的链接已失效，恢复后会重新发送。"),
        True,
    ),
    (
        "自动回执",
        INVITE,
        (
            "noreply@localhost",
            "系统通知",
            "您的邮件已送达，本邮件由系统发出，无需回复。",
        ),
        False,
    ),
    (
        "面试技巧",
        INVITE,
        (
            "星河校招 <news@localhost>",
            "面试前必看的十个技巧",
            "本期订阅为你整理了线上面试的常见问题。",
        ),
        False,
    ),
    (
        "别家宣讲",
        INVITE,
        (
            "青竹校招 <news@localhost>",
            "青竹校招宣讲会",
            "欢迎观看本周日的宣讲直播，感兴趣可以报名。",
        ),
        False,
    ),
    ("收到谢谢", PAPERS, (HR, "Re: 补充材料", "好的，谢谢配合，祝学习顺利。"), False),
]


def mail(mid: str, sender: str, subject: str, body: str) -> dict[str, Any]:
    return {"id": mid, "from": sender, "subject": subject, "body": body}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    gate = asyncio.Semaphore(8)
    with TemporaryDirectory() as folder, sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT 'w' AS id,'s' AS session,'t' AS thread,NULL AS item,? AS source",
            (json.dumps({"prompt": PURPOSE}),),
        ).fetchone()
        async with (
            httpx.AsyncClient(timeout=120, trust_env=False) as http,
            SQLiteStore(Path(folder), Clock(1797307200.0)) as store,
        ):
            client = Client(
                http,
                os.environ["DQX_MODEL_BASE_URL"],
                os.environ["DQX_MODEL_API_KEY"],
                os.environ["DQX_MODEL"],
            )
            usage = Usage(store, daily_usd=100)
            judge = Quarantine(client, usage, Rates())

            async def ask(
                messages: list[dict[str, Any]], known: list[str]
            ) -> list[dict[str, Any]]:
                for _ in range(3):
                    try:
                        return await classify_mail(judge, row, messages, known)
                    except (ModelError, ValueError, httpx.HTTPError):
                        await asyncio.sleep(2)
                raise RuntimeError("No verdict")

            async def one(
                case: tuple[str, tuple[str, str], tuple[str, str, str], bool], run: int
            ) -> dict[str, Any]:
                name, first, later, changes = case
                a, b = mail("1", HR, *first), mail("2", *later)
                async with gate:
                    together = await ask([a, b], [])
                    opening = (await ask([a], []))[0]
                    known = (
                        [f"〔1〕{opening['summary']}"] if opening["relevant"] else []
                    )
                    blind = (await ask([b], []))[0]
                    aware = (await ask([b], known))[0]
                return {
                    "case": name,
                    "changes": changes,
                    "run": run,
                    "together": together,
                    "first": opening,
                    "blind": blind,
                    "aware": aware,
                }

            rows = await asyncio.gather(
                *(one(c, n) for c in CASES for n in range(args.runs))
            )
            print("usage", await usage.daily())
    args.out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    for name, _, _, changes in CASES:
        g = [r for r in rows if r["case"] == name]
        print(
            name,
            "should tell" if changes else "should stay silent",
            "first",
            sum(r["first"]["relevant"] for r in g),
            "second alone",
            sum(r["blind"]["relevant"] for r in g),
            "second knowing",
            sum(r["aware"]["relevant"] for r in g),
            "together",
            [sum(r["together"][i]["relevant"] for r in g) for i in (0, 1)],
            "of",
            len(g),
        )


if __name__ == "__main__":
    asyncio.run(main())
