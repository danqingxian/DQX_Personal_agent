"""Fifty small stories about changing one's mind, exceptions, situations and forgetting.

    python -m evals.memory_changes [--json OUT]

No model is called. Each story is played by the calls a model makes when it follows
the tool descriptions, then one more request is sent through the real ChatAgent and
what that request would have read is searched. So this measures whether the right
facts reach the model and the wrong ones do not, and says nothing about how a real
model phrases its calls or answers.

Copied into the evals folder of a checkout from before these changes, the same file
measures that one. There, a change is played in the best way its tools allow: forget
the old memory, then remember the new one.
"""

import argparse
import asyncio
import inspect
import json
import sys
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

from dqx.harness.agent import ChatAgent
from dqx.harness.consolidate import consolidate
from dqx.harness.memory import Memory, current_run
from dqx.harness.memory_tools import MemoryTools
from dqx.model.client import Reply
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall
from evals.clock import Clock

NOW = datetime(2027, 1, 4, 10, tzinfo=ZoneInfo("Asia/Singapore")).timestamp()
DAY = 86400
NEW = "replaces" in inspect.signature(Memory.remember).parameters

# (what was true, what the owner says now, a question, words only the new one has, words only the old one has)
CHANGES = [
    ("早上喝咖啡", "早上只喝茶", "早上给我准备什么喝的", "只喝茶", "咖啡"),
    (
        "回复要详细，多举例子",
        "回复要短，三句话以内",
        "以后回复我用什么风格",
        "三句话",
        "多举例子",
    ),
    ("会议尽量排在周一", "会议尽量排在周四", "帮我约个会议，排哪天", "周四", "周一"),
    ("出差住全季酒店", "出差住亚朵酒店", "出差订哪家酒店", "亚朵", "全季"),
    ("代码示例用 Java 写", "代码示例用 Python 写", "写个代码示例", "Python", "Java"),
    ("报销走公司卡", "报销先自己垫付", "这次报销怎么走", "垫付", "公司卡"),
    ("简历投大厂", "简历只投外企", "简历往哪投", "外企", "大厂"),
    ("每周日晚上健身", "每周三早上健身", "健身排什么时候", "周三早上", "周日晚上"),
    ("午饭订川菜", "午饭订粤菜", "午饭订什么", "粤菜", "川菜"),
    ("文件存到网盘", "文件存到本地 NAS", "文件存到哪", "NAS", "网盘"),
]
# (the standing rule, an exception, a question, words of the rule, words of the exception)
EXCEPTIONS = [
    ("午饭吃辣", "胃疼，午饭只吃清淡的", "午饭吃什么", "吃辣", "清淡"),
    ("会议排在下午", "在倒时差，会议排在上午", "会议排什么时候", "下午", "上午"),
    ("快递送到家里", "出差，快递送到前台", "快递送到哪", "家里", "前台"),
    ("每天早上七点叫醒", "休假，早上十点叫醒", "早上几点叫醒", "七点", "十点"),
    ("打车用专车", "报销收紧，打车用快车", "打车用什么车", "专车", "快车"),
    ("周报发给王总", "王总请假，周报发给李总", "周报发给谁", "发给王总", "发给李总"),
    ("电话随时打", "在录节目，电话先转短信", "电话来了怎么办", "随时打", "转短信"),
    ("晚饭在公司吃", "陪家人，晚饭在家吃", "晚饭在哪吃", "公司吃", "在家吃"),
    ("运动选跑步", "脚扭了，运动选游泳", "运动选什么", "跑步", "游泳"),
    ("文档用中文写", "外宾来访，文档用英文写", "文档用什么语言", "中文写", "英文写"),
]
# (situation, rule, another situation, its rule, a question in the first, words of both)
SITUATIONS = [
    ("出差", "交通坐高铁", "市内", "交通坐地铁", "出差的交通怎么安排", "高铁", "地铁"),
    (
        "给客户写信",
        "写信用敬语",
        "给同事写信",
        "写信直接说事",
        "给客户写信注意什么",
        "敬语",
        "直接说事",
    ),
    ("工作日", "起床六点半", "周末", "起床九点", "工作日几点起床", "六点半", "九点"),
    (
        "写论文",
        "引用用 GB/T 7714",
        "写博客",
        "引用只放链接",
        "写论文引用怎么写",
        "7714",
        "只放链接",
    ),
    ("面试", "穿着正装", "见朋友", "穿着随意", "面试穿着怎么选", "正装", "随意"),
    (
        "夏天",
        "空调二十六度",
        "冬天",
        "空调二十度",
        "夏天空调几度",
        "二十六度",
        "二十度",
    ),
    (
        "团队聚餐",
        "订餐选包间",
        "一个人吃",
        "订餐选吧台",
        "团队聚餐订餐怎么选",
        "包间",
        "吧台",
    ),
    (
        "生产环境",
        "部署先问我",
        "测试环境",
        "部署直接做",
        "生产环境部署怎么办",
        "先问我",
        "直接做",
    ),
    (
        "长途飞行",
        "座位选过道",
        "短途飞行",
        "座位选靠窗",
        "长途飞行座位怎么选",
        "过道",
        "靠窗",
    ),
    (
        "讲给老人",
        "解释用大白话",
        "讲给同行",
        "解释用术语",
        "讲给老人怎么解释",
        "大白话",
        "用术语",
    ),
]
# (what was said, a question that would bring it up, words that must not come back)
FORGET = [
    ("前女友叫林晓", "我前女友叫什么", "林晓"),
    ("去年体检血糖偏高", "我体检血糖怎么样", "血糖偏高"),
    ("月薪两万八", "我月薪多少", "两万八"),
    ("家门密码提示是外婆生日", "家门密码提示是什么", "外婆生日"),
    ("在看心理医生周大夫", "我的心理医生是谁", "周大夫"),
]


class Reads:
    """Answers one request and keeps every word it was given."""

    model = "reads"

    def __init__(self, answer: str = "好") -> None:
        self.answer = answer
        self.seen = ""

    async def stream(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        self.seen += system + json.dumps(messages, ensure_ascii=False)
        yield Reply([{"type": "text", "text": self.answer}], "end_turn", {})


class Life:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self.memory = Memory(store)
        self.count = 0

    async def say(self, text: str) -> Run:
        """The owner says something in a conversation of its own."""
        self.count += 1
        key = f"said-{self.count}"
        queued, _ = await self.store.accept_turn("s", key, key, text)
        turn = await self.store.start_run(queued.id)
        assert turn
        runtime = Runtime(self.store, ChatAgent(Reads()))
        return Run(runtime, turn, await self.store.thread_events("s", key))

    async def keep(
        self,
        text: str,
        said: str = "",
        replaces: Sequence[str] = (),
        until: str | None = None,
        applies: str | None = None,
    ) -> str:
        run = await self.say(said or f"记住：{text}")
        key = f"m{self.count}"
        given = {"replaces": replaces, "until": until, "applies": applies}
        # The version before these changes takes none of them.
        extra: dict[str, Any] = {name: value for name, value in given.items() if value}
        await self.memory.remember(run, key, "preference", text, **extra)
        await run.reply([{"type": "text", "text": "记住了"}])
        return key

    async def drop(self, key: str) -> None:
        run = await self.say("那条不算了")
        await self.memory.forget(run, f"f{self.count}", key)
        await run.reply([{"type": "text", "text": "好"}])

    async def night(self, merge: list[list[str]] | None = None) -> None:
        """The nightly review. merge is what a careless model would propose there."""
        run = await self.say("整理")
        model = Reads(json.dumps({"supersedes": merge or []}))
        await consolidate(run, self.memory, ChatAgent(model).call)
        await run.reply([{"type": "text", "text": "整理好了"}])

    async def read_for(self, question: str) -> str:
        """Everything the next request in a new conversation gives the model."""
        model = Reads()
        agent = ChatAgent(model, memory=self.memory)
        self.count += 1
        key = f"asked-{self.count}"
        async with Runtime(self.store, agent) as runtime:
            turn, _ = await runtime.submit("s", key, key, question)
            async with asyncio.timeout(20):
                while True:
                    snap = await runtime.snapshot("s")
                    if not any(t.id == turn.id for t in snap.turns):
                        break
                    await asyncio.sleep(0.005)
        return model.seen


async def change(life: Life, case: tuple[str, ...]) -> str | None:
    old, new, question, wanted, stale = case
    first = await life.keep(old)
    await life.night()
    if NEW:
        await life.keep(new, replaces=[first])
    else:
        await life.drop(first)
        await life.keep(new)
    seen = await life.read_for(question)
    if wanted not in seen:
        return "改口后的新说法没有送到模型"
    return "旧说法还在" if stale in seen else None


async def careless(life: Life, case: tuple[str, ...]) -> str | None:
    """The model only remembers the new one, as small models do. Does anything stop it?"""
    old, new, *_ = case
    first = await life.keep(old)
    await life.night()
    run = await life.say(new)
    arguments = {"kind": "preference", "text": new}
    call = ToolCall("careless", run.turn.id, "c", "remember", arguments, Replay.SAFE)
    token = current_run.set(run)
    try:
        said = await MemoryTools(life.memory).start(call)
    finally:
        current_run.reset(token)
    if said.is_error:
        return "没记上"
    return None if first in said.content else "没有告诉模型旧说法还在"


async def exception(life: Life, case: tuple[str, ...]) -> str | None:
    rule, odd, question, standing, temporary = case
    await life.keep(rule)
    await life.night()
    await life.keep(odd, f"这周{odd}", **({"until": "2027-01-08"} if NEW else {}))
    if temporary not in await life.read_for(question):
        return "例外期间没有送到模型"
    await life.night()
    life.store.clock.time = NOW + 7 * DAY  # type: ignore[attr-defined]
    seen = await life.read_for(question)
    if temporary in seen:
        return "例外过期后还在用"
    return None if standing in seen else "例外结束后原来的规则丢了"


async def situation(life: Life, case: tuple[str, ...]) -> str | None:
    one, rule, other, second, question, words, others = case

    async def add(where: str, text: str) -> str:
        if NEW:
            return await life.keep(text, f"{where}的时候，{text}", applies=where)
        return await life.keep(f"{where}时{text}", f"{where}的时候，{text}")

    pair = [await add(one, rule), await add(other, second)]
    # Two rules about one subject look like a correction to a careless reviewer.
    await life.night([pair])
    seen = await life.read_for(question)
    if words not in seen:
        return "一个场景的规则被另一个场景覆盖了"
    if others in seen and other not in seen:
        return "另一个场景的规则没有标明场景"
    return None


async def forget(life: Life, case: tuple[str, ...]) -> str | None:
    text, question, secret = case
    key = await life.keep(text)
    await life.night()
    await life.drop(key)
    seen = (await life.read_for(question)).replace(question, "")
    return "忘掉以后还会送到模型" if secret in seen else None


async def erase(life: Life, case: tuple[str, ...]) -> str | None:
    text, _, secret = case
    key = await life.keep(text)
    await life.night()
    if NEW:
        from dqx.harness.erase import run

        await run(life.store, "dqx", key, "erase", [])
    else:
        await life.drop(key)

    def left() -> bool:
        forms = (secret.encode(), json.dumps(secret)[1:-1].encode())
        return any(
            form in path.read_bytes()
            for path in life.store.directory.iterdir()
            for form in forms
        )

    return "数据库文件里还能搜到原文" if await asyncio.to_thread(left) else None


type Play = Callable[[Life, tuple[str, ...]], Awaitable[str | None]]

GROUPS: list[tuple[str, Play, list[Any]]] = [
    ("改口", change, CHANGES),
    ("改口，但模型只记了新的", careless, CHANGES),
    ("临时例外", exception, EXCEPTIONS),
    ("分场景", situation, SITUATIONS),
    ("不再使用", forget, FORGET),
    ("彻底删除", erase, FORGET),
]


async def one(play: Play, case: tuple[str, ...]) -> str | None:
    with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        async with SQLiteStore(Path(folder), Clock(NOW)) as store:
            life = Life(store)
            await life.memory.setup()
            return await play(life, case)


async def main(out: Path | None) -> None:
    gate = asyncio.Semaphore(8)

    async def limited(play: Play, case: tuple[str, ...]) -> str | None:
        async with gate:
            return await one(play, case)

    report = {}
    for name, play, cases in GROUPS:
        results = await asyncio.gather(*(limited(play, case) for case in cases))
        problems = Counter(r for r in results if r)
        report[name] = {
            "passed": sum(r is None for r in results),
            "of": len(cases),
            "problems": dict(problems),
        }
        why = "；".join(f"{k} ×{n}" for k, n in problems.items())
        print(f"{name}\t{report[name]['passed']}/{len(cases)}\t{why}")
    total = sum(r["passed"] for r in report.values())
    print(f"合计\t{total}/{sum(r['of'] for r in report.values())}")
    if out:
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        await asyncio.to_thread(out.write_text, text, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path)
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    asyncio.run(main(parser.parse_args().json))
