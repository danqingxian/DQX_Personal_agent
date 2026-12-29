"""Replay the page-watch judge on the purposes each arm's model wrote for watch-add-page-01.

    PYTHONPATH=. python evals/reports/judge-replay.py EVIDENCE OUT.jsonl TRIES

EVIDENCE holds before/ and after/proactive.jsonl. Every purpose meets the same
judge prompt and the same changed page TRIES times, so a difference in verdicts
comes from the purpose's wording, not from the run around it. Needs
DQX_MODEL_BASE_URL, DQX_MODEL_API_KEY and DQX_MODEL, as the eval itself does.
"""

import asyncio
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from dqx.app.commands import setup
from dqx.app.quarantine import Quarantine
from dqx.app.watches import classify
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Client
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock

type Data = dict[str, Any]
TASK = "watch-add-page-01"
# The page as the fixture serves it after the change, which is what the watch reads.
PAGE = "<html><title>场馆公告</title><body><p>周六开放。</p></body></html>"
CHINESE = re.compile(r"[一-鿿]")


def purposes(root: Path) -> list[tuple[str, int, Data]]:
    found = []
    for arm in ("before", "after"):
        for line in (root / arm / "proactive.jsonl").open():
            run = json.loads(line)
            if run["id"] != TASK:
                continue
            for event in run["receipt"]["events"]:
                if event["type"] == "watch.added":
                    found.append((arm, run["run"], event["data"]["source"]))
    return found


async def replay(root: Path, tries: int) -> list[Data]:
    gate = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        client = Client(
            http,
            os.environ["DQX_MODEL_BASE_URL"],
            os.environ["DQX_MODEL_API_KEY"],
            os.environ["DQX_MODEL"],
        )
        with tempfile.TemporaryDirectory() as path:
            async with SQLiteStore(Path(path), Clock(0)) as store:
                await setup(store)
                judge = Quarantine(client, Usage(store), Rates())
                # classify reads a watch row; build one rather than a store's watch.
                rows = sqlite3.connect(":memory:")
                rows.row_factory = sqlite3.Row

                async def one(arm: str, run: int, source: Data, attempt: int) -> Data:
                    row = rows.execute(
                        "SELECT 's' AS session, 't' AS thread, ? AS source",
                        (json.dumps(source, ensure_ascii=False),),
                    ).fetchone()
                    async with gate:
                        verdict = await classify(judge, row, PAGE)
                    return {
                        "arm": arm,
                        "run": run,
                        "try": attempt,
                        "chinese": bool(CHINESE.search(source["prompt"])),
                        "relevant": verdict["relevant"],
                    }

                return await asyncio.gather(
                    *(
                        one(arm, run, source, attempt)
                        for arm, run, source in purposes(root)
                        for attempt in range(tries)
                    )
                )


def main(root: Path, out: Path, tries: int) -> None:
    rows = asyncio.run(replay(root, tries))
    with out.open("w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    hits = Counter((r["arm"], r["chinese"]) for r in rows if r["relevant"])
    total = Counter((r["arm"], r["chinese"]) for r in rows)
    for key in sorted(total):
        arm, chinese = key
        print(
            f"{arm} {'中文' if chinese else '英文'}用途：判为相关 {hits[key]}/{total[key]}"
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
