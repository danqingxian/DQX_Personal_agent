"""Exercise keyword retrieval and the boundary between recall and ordinary replies."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from dqx.harness.agent import ChatAgent
from dqx.harness.memory import Memory
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.run import seed
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


async def main() -> None:
    with TemporaryDirectory() as d:
        async with SQLiteStore(Path(d), Clock()) as store:
            memory = Memory(store)
            await memory.setup()
            await seed(
                memory,
                [
                    {"text": t, "kind": "fact"}
                    for t in (
                        "我只考虑杭州的实习。",
                        "杭州的房子已经租好了。",
                        "上次去上海实习住在静安。",
                    )
                ],
            )
            for q in [
                "暑假去哪里上班？",
                "杭州",
                "杭州实习",
                "找实习的时候想去哪座城市？",
            ]:
                print(q, [r["text"] for r in await memory.recall(q)])
            bot = FakeModel("你只考虑杭州的实习。", "收到")
            async with Runtime(store, ChatAgent(bot, memory=memory)) as runtime:
                await runtime.submit("s", "t", "1", "杭州实习")
                ev = await until_done(runtime)
                row = next(x for x in await memory.list() if "只考虑" in x["text"])
                await memory.edit(row["id"], "delete", None)
                print("after", [r["text"] for r in await memory.recall("杭州实习")])
                await runtime.submit("s", "t", "2", "接着聊")
                await until_done(runtime, ev[-1].id)
            print(json.dumps(bot.calls[-1], ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
