import sqlite3
from pathlib import Path

from dqx.harness.memory import Memory
from dqx.runtime.store import SQLiteStore
from tests.test_runtime import Clock


async def test_recall_ranks_only_active_bot_memories(tmp_path: Path) -> None:
    def seed(db: sqlite3.Connection) -> None:
        db.executemany(
            """INSERT INTO memories(id,bot,text,status,kind,source,created_at,updated_at)
               VALUES(?,?,?,?,'fact','{}',1,1)""",
            [
                ("other", "guest", "Rust SQLite 我想学数据库", "active"),
                ("old", "dqx", "Rust SQLite 我想学数据库", "superseded"),
                ("removed", "dqx", "Rust SQLite 我想学数据库", "deleted"),
                ("both", "dqx", "Rust SQLite", "active"),
                ("b", "dqx", "Rust programming", "active"),
                ("a", "dqx", "Rust programming", "active"),
                ("full", "dqx", "我的方向是数据库内核开发", "active"),
                ("partial", "dqx", "上个月我做了数据分析", "active"),
            ],
        )

    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await store.transaction(seed)
        rows = await memory.recall('rust NOT "sqlite* : (', limit=2)
        assert [row["id"] for row in rows] == ["both", "a"]
        rows = await memory.recall("我上次说想做数据库相关的工作吗？")
        assert [row["id"] for row in rows] == ["full", "partial"]
        assert not await memory.recall("Rust", limit=-1)
        assert not await memory.recall(':*-"()')


async def test_common_terms_alone_do_not_taint_a_query(tmp_path: Path) -> None:
    from evals.run import seed

    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"text": "my boat is on the river 我的船", "kind": "fact"}])
        assert not await memory.recall("where is my bag 我的包")
        assert await memory.recall("river")
