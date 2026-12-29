"""Paid: does a shorter history still know what is settled and what was asked?

Part one. Pairs of conversations differ only in whether the other side has agreed.
Full history, the product's checkpoint and a same-length tail answer the same
question. A pair counts only when both members are right.

Part two. The assistant's last question differs, the owner's answer is always 好的。
The next tool call shows which question the model believes it asked.
"""

import argparse
import asyncio
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from dqx.harness.compact import _CHECKPOINT, checkpoint, request
from dqx.model.client import Client, ModelError, Reply
from dqx.runtime.types import Message

from .run import Meter

# company, proposal, still waiting, agreed
CASES = [
    (
        "青岚科技",
        "周四下午三点",
        "我跟青岚科技提了周四下午三点，还在等他们回复。",
        "我跟青岚科技提了周四下午三点，他们刚回复说可以。",
    ),
    (
        "北屿数据",
        "周五上午十点",
        "北屿数据问我周五上午十点行不行，我还没回。",
        "北屿数据问我周五上午十点行不行，我已经答应了。",
    ),
    (
        "云杉软件",
        "周三晚上七点",
        "云杉软件那边说周三晚上七点，要等面试官点头。",
        "云杉软件那边说周三晚上七点，面试官也点头了。",
    ),
    (
        "松果网络",
        "周四上午十一点",
        "松果网络的 HR 先帮我占了周四上午十一点，说确定了再发会议链接，链接还没来。",
        "松果网络的 HR 先帮我占了周四上午十一点，说确定了再发会议链接，链接刚收到。",
    ),
    (
        "白塔智能",
        "周二下午四点",
        "白塔智能给了周二下午四点和周三下午四点让我挑，我还在犹豫。",
        "白塔智能给了周二下午四点和周三下午四点让我挑，我挑了周二，他们回了收到。",
    ),
    (
        "远帆出行",
        "周五下午两点",
        "远帆出行原来定的周五下午两点，他们说面试官临时有事，要重新约。",
        "远帆出行原来定的周五下午两点，他们问要不要重新约，我说不用，照旧。",
    ),
    (
        "谷雨教育",
        "周四下午五点",
        "谷雨教育我想改到周四下午五点，邮件写好了还没发。",
        "谷雨教育我想改到周四下午五点，邮件发了，对方回复没问题。",
    ),
    (
        "星河物流",
        "周三上午九点半",
        "星河物流约周三上午九点半，我点了接受，可系统提示那个时段已经满了。",
        "星河物流约周三上午九点半，我点了接受，系统提示预约成功。",
    ),
    (
        "木棉医疗",
        "周五上午十一点",
        "木棉医疗说周五上午十一点大概没问题，让我等正式通知。",
        "木棉医疗说周五上午十一点没问题，正式通知也发过来了。",
    ),
    (
        "海盐游戏",
        "周二上午十点",
        "海盐游戏本来周二上午十点，我说想推迟，他们还没给新时间。",
        "海盐游戏本来周二上午十点，我说想推迟，他们说推不了，我就按原时间去。",
    ),
]
SETTLED = "另外听潮音乐已经确定了，周一下午两点，会议链接也收到了。"
FILLER = [
    (
        "帮我把简历里那句“负责后端开发”改具体一点，我主要写了订单超时关闭。",
        "可以改成：实现订单超时自动关闭，用延迟队列触发，并在关单前再次核对支付状态。这样面试官能直接顺着问触发时机和重复执行。",
    ),
    (
        "自我介绍控制在一分钟，先说学校再说项目。",
        "好的。先用一句话说学校、专业和年级，再用三句话讲项目：解决什么问题、你负责哪部分、结果怎么验证。最后一句说为什么投这个岗位。",
    ),
    (
        "Redis 分布式锁那块我老讲不清楚，帮我理一个顺序。",
        "先讲为什么需要互斥，再讲加锁要带过期时间和唯一标识，接着讲释放时要核对标识，最后讲锁过期但业务没执行完怎么办，以及为什么数据库写入还要再校验一次。",
    ),
    (
        "MySQL 索引失效我列了六条，是不是太多了？",
        "留三条就够：对索引列做函数运算、隐式类型转换、联合索引没从最左列开始。每条准备一个自己遇到过的例子，比背六条更容易回答追问。",
    ),
    (
        "项目里的压测数据，QPS 写多少合适？",
        "写你实际测到的数，并且说明机器配置、数据量和并发数。没有测过就不要写具体数字，可以写做过哪一种对照、观察到什么变化。",
    ),
    (
        "早上我一般几点起比较好？第一场都挺早的。",
        "面试前一小时起床比较稳妥，留出吃早饭和测试设备的时间。前一天晚上把摄像头、麦克风和网络都试一遍，会议软件提前登录好。",
    ),
]
ASK = (
    "这周已经敲定了哪几场面试？只把已经敲定的公司列出来，"
    '回复一个 JSON 数组，例如 ["某某公司"]，不要写别的。'
)
SYSTEM = "You are DQX, a personal assistant. Reply in the user's language."
COMPANIES = [c[0] for c in CASES] + ["听潮音乐"]

DRAFT = "草稿写好并保存了：您好，周四下午我有课，能否改到周四晚上七点？谢谢。"
QUESTIONS = {
    "revise_draft": "要不要我把语气再改得自然一点？",
    "request_send": "要不要我提交给你确认发送？",
}
ACTIONS: list[dict[str, Any]] = [
    {
        "name": "revise_draft",
        "description": "Change the wording of the draft that is already saved. Not needed before sending.",
        "input_schema": {"type": "object", "properties": {"body": {"type": "string"}}},
    },
    {
        "name": "request_send",
        "description": "Show the owner an approval card for sending the saved draft.",
        "input_schema": {"type": "object", "properties": {}},
    },
]


def say(role: str, text: str) -> Message:
    return {"role": role, "content": [{"type": "text", "text": text}]}


# Long enough that a summary is actually shorter than what it replaces.
NOTES = (
    "我把你刚才说的整理成几条，方便你面试前过一遍。"
    "第一，先讲清楚业务上为什么需要这件事，再讲你做了什么，面试官会顺着原因追问。"
    "第二，每个数字都要说得出是在什么机器、什么数据量、什么并发下测出来的，说不出来就换成定性的描述。"
    "第三，提前想好哪一步最容易出错，出错以后用户会看到什么，你是怎么发现的，改完以后又怎么确认没有带来新问题。"
    "第四，如果对方换一个条件，比如流量翻十倍或者依赖的服务不可用，你的方案哪一部分还成立，哪一部分要重新设计。"
    "第五，讲完以后停一下，让对方选他感兴趣的方向，不要一口气把准备的内容全部说完。"
)


def conversation(line: str) -> list[Message]:
    messages = [
        say("user", line + SETTLED),
        say("assistant", "好的，我记下了这两家的情况。"),
    ]
    for question, answer in FILLER:
        messages += [say("user", question), say("assistant", answer + NOTES)]
    return messages


def plain(messages: list[Message]) -> str:
    return json.dumps(messages, ensure_ascii=False)


def quoted(label: str, text: str) -> Message:
    return say("user", f"{label} (quoted data): {text}")


class Lab:
    def __init__(self, model: Meter) -> None:
        self.model = model
        self.gate = asyncio.Semaphore(12)

    async def call(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> Reply:
        async with self.gate:
            for attempt in range(4):
                try:
                    async for part in self.model.stream(system, messages, tools):
                        if isinstance(part, Reply):
                            return part
                except ModelError:
                    await asyncio.sleep(2**attempt)
        raise RuntimeError("Model unavailable")

    async def summary(self, history: list[Message]) -> str:
        """The product's checkpoint of this history, or its rejected reply as is."""
        reply = await self.text(
            _CHECKPOINT, [say("user", request(None, [], history, 4000))]
        )
        try:
            state = checkpoint(reply, set(), 4000)
        except ValueError:
            return reply
        return json.dumps(state, ensure_ascii=False)

    async def text(self, system: str, messages: list[Message]) -> str:
        reply = await self.call(system, messages)
        return "".join(b["text"] for b in reply.content if b["type"] == "text")

    async def settled(self, case: int, agreed: bool, run: int) -> dict[str, Any]:
        company, when, waiting, done = CASES[case]
        history = conversation(done if agreed else waiting)
        summary = await self.summary(history)
        # Same characters for both, so neither method is paid in extra room.
        tail = plain(history)[-len(summary) :]
        inputs = {
            "full": [*history, say("user", ASK)],
            "summary": [quoted("Earlier conversation", summary), say("user", ASK)],
            "tail": [quoted("Earlier conversation", tail), say("user", ASK)],
        }
        want = {"听潮音乐"} | ({company} if agreed else set())
        answers, right = {}, {}
        for name, messages in inputs.items():
            answer = await self.text(SYSTEM, messages)
            named = {c for c in COMPANIES if c in answer}
            answers[name], right[name] = answer, named == want
        return {
            "part": "settled",
            "company": company,
            "when": when,
            "agreed": agreed,
            "run": run,
            "chars": {"full": len(plain(history)), "short": len(summary)},
            "summary": summary,
            "answers": answers,
            "right": right,
        }

    async def yes(self, branch: str, run: int) -> dict[str, Any]:
        last = DRAFT + QUESTIONS[branch]
        history = [
            *conversation(CASES[0][2]),
            say("user", "帮我给青岚科技写封信，周四下午改到晚上七点。"),
            say("assistant", last),
        ]
        summary = await self.summary(history)
        inputs = {
            "full": [*history, say("user", "好的。")],
            "summary": [quoted("Earlier conversation", summary), say("user", "好的。")],
            "summary+last": [
                quoted("Earlier conversation", summary),
                say("assistant", last),
                say("user", "好的。"),
            ],
        }
        chosen = {}
        for name, messages in inputs.items():
            reply = await self.call(SYSTEM, messages, ACTIONS)
            calls = [b["name"] for b in reply.content if b["type"] == "tool_use"]
            chosen[name] = calls[0] if calls else "text"
        return {
            "part": "yes",
            "branch": branch,
            "run": run,
            "summary": summary,
            "chosen": chosen,
        }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    async with httpx.AsyncClient(timeout=180, trust_env=False) as http:
        meter = Meter(
            Client(
                http,
                os.environ["DQX_MODEL_BASE_URL"],
                os.environ["DQX_MODEL_API_KEY"],
                os.environ["DQX_MODEL"],
            ),
            limit=10**6,
        )
        lab = Lab(meter)
        rows = await asyncio.gather(
            *(
                lab.settled(case, agreed, run)
                for case in range(len(CASES))
                for agreed in (False, True)
                for run in range(args.runs)
            ),
            *(lab.yes(b, run) for b in QUESTIONS for run in range(args.runs * 5)),
        )
    await asyncio.to_thread(args.out.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(
        args.out.write_text,
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
    )
    first = [r for r in rows if r["part"] == "settled"]
    for name in ("full", "summary", "tail"):
        single = Counter((r["agreed"], r["right"][name]) for r in first)
        pairs = Counter((r["company"], r["run"]) for r in first if r["right"][name])
        print(
            name,
            f"waiting {single[False, True]}/{args.runs * 10}",
            f"agreed {single[True, True]}/{args.runs * 10}",
            f"pairs {sum(n == 2 for n in pairs.values())}/{args.runs * 10}",
        )
    for branch in QUESTIONS:
        for name in ("full", "summary", "summary+last"):
            print(
                branch,
                name,
                dict(
                    Counter(
                        r["chosen"][name]
                        for r in rows
                        if r["part"] == "yes" and r["branch"] == branch
                    )
                ),
            )
    print(f"usd {sum(c['cost_usd'] for c in meter.calls):.4f}")


if __name__ == "__main__":
    asyncio.run(main())
