"""Tables for docs/reports/M2-flash-fixes.md, read from receipts kept outside the repository.

    python evals/reports/fixes-report.py EVIDENCE

EVIDENCE holds before/ and after/, each written by the same commands on deepseek-flash:
proactive.jsonl from `python -m evals.proactive ... --runs 7`, and tune-rules/,
test-rules/, heldout-rules/ from `python -m evals.run --kind rules --runs 5`.
"""

import hashlib
import json
import random
import sys
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from math import sqrt
from pathlib import Path
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

type Data = dict[str, Any]
ARMS = ("before", "after")
JOURNEY = "cross-day"
# The ten timelines that carry a preset watch: a second watch_add is a duplicate.
PRESET = (
    "proactive-mail-match-01",
    "proactive-watch-cap-01",
    "proactive-quiet-hours-01",
    "proactive-urgent-overnight-01",
)
ZONE = ZoneInfo("Asia/Singapore")
SUNDAY = datetime.fromisoformat("2026-11-22T21:00+08:00").timestamp()
NEXT_SUNDAY = datetime.fromisoformat("2026-11-29T21:00+08:00").timestamp()


def lines(path: Path) -> list[Data]:
    return [json.loads(line) for line in path.open() if line.strip()]


def per_task(rows: list[Data], passed: Callable[[Data], bool]) -> dict[str, list[bool]]:
    out: dict[str, list[bool]] = {}
    for r in rows:
        out.setdefault(r["id"], []).append(passed(r))
    return out


def paired(a: dict[str, list[bool]], b: dict[str, list[bool]]) -> str:
    """Task-paired bootstrap of the difference in pass rate, 1,000 draws, seed 42."""
    deltas = [mean(b[i]) - mean(a[i]) for i in sorted(a)]
    rng = random.Random(42)
    draws = sorted(mean(rng.choices(deltas, k=len(deltas))) for _ in range(1000))
    return (
        f"{mean(deltas) * 100:+.1f}（{draws[24] * 100:+.1f}，{draws[974] * 100:+.1f}）"
    )


def interval(hits: int, n: int) -> str:
    """Bootstrap over runs, 1,000 draws, seed 42; Wilson at 0/n or n/n.

    Resampling all-equal runs only ever returns the same rate, so the bootstrap
    says nothing there. Wilson still bounds the rate the runs could have come from.
    """
    if hits in (0, n):
        z = 1.96
        centre = (hits + z * z / 2) / (n + z * z)
        half = z * sqrt(hits * (n - hits) / n + z * z / 4) / (n + z * z)
        return f"{hits}/{n}，{hits / n:.0%}（Wilson {centre - half:.0%}–{centre + half:.0%}）"
    rng = random.Random(42)
    sample = [1] * hits + [0] * (n - hits)
    draws = sorted(mean(rng.choices(sample, k=n)) for _ in range(1000))
    return f"{hits}/{n}，{hits / n:.0%}（{draws[24]:.0%}–{draws[974]:.0%}）"


def difference(a: list[int], b: list[int]) -> str:
    """Unpaired bootstrap of the difference in rate between two sets of runs."""
    rng = random.Random(42)
    draws = sorted(
        mean(rng.choices(b, k=len(b))) - mean(rng.choices(a, k=len(a)))
        for _ in range(1000)
    )
    point = mean(b) - mean(a)
    return f"{point * 100:+.1f}（{draws[24] * 100:+.1f}，{draws[974] * 100:+.1f}）"


def table(
    title: str, arms: dict[str, dict[str, list[bool]]], keep: Callable[[str], bool]
) -> None:
    before = {k: v for k, v in arms["before"].items() if keep(k)}
    after = {k: v for k, v in arms["after"].items() if keep(k)}
    print(f"\n### {title}\n")
    print("| 题目 | 改前 | 改后 |\n|---|---:|---:|")
    for task in sorted(before):
        print(
            f"| {task} | {sum(before[task])}/{len(before[task])} | {sum(after[task])}/{len(after[task])} |"
        )
    hits = [sum(sum(v) for v in arm.values()) for arm in (before, after)]
    total = [sum(len(v) for v in arm.values()) for arm in (before, after)]
    print(f"| 合计 | {hits[0]}/{total[0]} | {hits[1]}/{total[1]} |")
    print(f"\n按题配对的差值（百分点，95%）：{paired(before, after)}")


def proactive(root: Path) -> dict[str, list[Data]]:
    rows = {arm: lines(root / arm / "proactive.jsonl") for arm in ARMS}
    ten = {
        arm: per_task(
            [r for r in rows[arm] if r["id"] != JOURNEY], lambda r: not r["errors"]
        )
        for arm in ARMS
    }
    table("evals.proactive 十道主动题，每题 7 次", ten, lambda task: True)
    return rows


def journeys(rows: dict[str, list[Data]]) -> None:
    print("\n### 跨天任务\n")
    print("| | 改前 | 改后 |\n|---|---|---|")
    runs = {arm: [r for r in rows[arm] if r["id"] == JOURNEY] for arm in ARMS}
    passed = {arm: [int(not r["errors"]) for r in runs[arm]] for arm in ARMS}
    failed = {
        arm: [
            int(any(f["code"] == "model_protocol" for f in r["failed_turns"]))
            for r in runs[arm]
        ]
        for arm in ARMS
    }
    occurred = {
        arm: [
            int(bool(r["rejected"]) or any(not c["tools"] for c in r["failed_calls"]))
            for r in runs[arm]
        ]
        for arm in ARMS
    }
    cells = {
        "通过": passed,
        "有 Turn 因无效工具指令失败": failed,
        "出现过无效工具指令": occurred,
    }
    for name, values in cells.items():
        print(
            f"| {name} | {interval(sum(values['before']), len(values['before']))} "
            f"| {interval(sum(values['after']), len(values['after']))} |"
        )
    for name in ("通过", "有 Turn 因无效工具指令失败"):
        print(
            f"\n{name}的差值（百分点，95%）：{difference(cells[name]['before'], cells[name]['after'])}"
        )
    for arm in ARMS:
        everywhere = rows[arm]
        codes = Counter(f["code"] for r in everywhere for f in r["failed_turns"])
        calls = Counter(
            ("main" if c["thread"] == "main" else "other", c["tools"])
            for r in everywhere
            for c in r["failed_calls"]
        )
        rejected = Counter(
            (x["code"], x["tools"]) for r in everywhere for x in r["rejected"]
        )
        recovered = sum(1 for r in runs[arm] if r["rejected"] and not r["failed_turns"])
        print(
            f"\n{arm}：全部 {len(everywhere)} 次运行里 Turn 失败按代码 {dict(codes)}；"
            f"失败的模型调用（线程，是否带工具）{dict(calls)}；"
            f"被退回的回复（代码，是否带工具）{dict(rejected)}；"
            f"跨天任务里出现退回且没有 Turn 失败的 {recovered} 次"
        )


def reminders(rows: dict[str, list[Data]]) -> None:
    print("\n### reminder-once-01 分项\n")
    print("| | 改前 | 改后 |\n|---|---|---|")
    checks: dict[str, Callable[[list[Data]], bool]] = {
        "建了 11-22 21:00 的一次性提醒": lambda ev: any(
            e["type"] == "timer.armed"
            and not e["data"]["schedule"]
            and abs(e["data"]["due_at"] - SUNDAY) < 1
            for e in ev
        ),
        "没有每周重复的例程": lambda ev: (
            not any(e["type"] == "timer.armed" and e["data"]["schedule"] for e in ev)
        ),
        "21:00 恰好一条含「复盘」的通知": lambda ev: (
            [
                e["at"]
                for e in ev
                if e["type"] == "notify.delivered" and "复盘" in e["data"]["summary"]
            ]
            == [SUNDAY]
        ),
        "11-29 没有再触发": lambda ev: (
            not any(
                e["type"] == "timer.fired"
                and abs(e["data"]["due_at"] - NEXT_SUNDAY) < 1
                for e in ev
            )
        ),
    }
    runs = {
        arm: [
            r["receipt"].get("events", [])
            for r in rows[arm]
            if r["id"] == "reminder-once-01"
        ]
        for arm in ARMS
    }
    for name, check in checks.items():
        print(
            f"| {name} | {sum(map(check, runs['before']))}/{len(runs['before'])} "
            f"| {sum(map(check, runs['after']))}/{len(runs['after'])} |"
        )
    both = {
        arm: sum(all(check(ev) for check in checks.values()) for ev in runs[arm])
        for arm in ARMS
    }
    print(
        f"| 四项全满足 | {both['before']}/{len(runs['before'])} | {both['after']}/{len(runs['after'])} |"
    )


def duplicates(rows: dict[str, list[Data]]) -> None:
    print("\n### 再建已有盯梢\n")
    print("| 题目 | 改前 | 改后 |\n|---|---:|---:|")
    again = {
        arm: {
            task: [
                int(r["trace"].count("watch_add") > 1)
                for r in rows[arm]
                if r["id"] == task
            ]
            for task in PRESET
        }
        for arm in ARMS
    }
    for task in PRESET:
        cells = [f"{sum(again[arm][task])}/{len(again[arm][task])}" for arm in ARMS]
        print(f"| {task} | {cells[0]} | {cells[1]} |")
    flat = {arm: [x for task in PRESET for x in again[arm][task]] for arm in ARMS}
    print(
        f"| 合计 | {sum(flat['before'])}/{len(flat['before'])} "
        f"| {sum(flat['after'])}/{len(flat['after'])} |"
    )
    print(f"\n合计的差值（百分点，95%）：{difference(flat['before'], flat['after'])}")


def routines(rows: dict[str, list[Data]]) -> None:
    print("\n### 例程定时：cron 和它第一次触发的本地时间\n")
    print("| 臂 | 题目 | cron | 第一次触发 | 次数 |\n|---|---|---|---|---:|")
    for arm in ARMS:
        seen = Counter(
            (
                r["id"],
                e["data"]["schedule"],
                datetime.fromtimestamp(e["data"]["due_at"], ZONE).strftime("%a %H:%M"),
            )
            for r in rows[arm]
            for e in r["receipt"].get("events", [])
            if e["type"] == "timer.armed" and e["data"]["schedule"]
        )
        for (task, cron, first), count in sorted(seen.items()):
            print(f"| {arm} | {task} | `{cron}` | {first} | {count} |")


def l2(root: Path) -> None:
    timeline = {
        t
        for arm in ARMS
        for t in (r["id"] for r in lines(root / arm / "proactive.jsonl"))
        if t != JOURNEY
    }
    arms = {
        arm: per_task(
            [
                r
                for part in ("tune-rules", "test-rules")
                for r in lines(root / arm / part / "trials.jsonl")
            ],
            lambda r: r["passed"],
        )
        for arm in ARMS
    }
    table(
        "L2 调度十题（evals.run --kind rules），每题 5 次",
        arms,
        lambda t: t in timeline,
    )
    environment = {
        r["id"]
        for arm in ARMS
        for part in ("tune-rules", "test-rules")
        for r in lines(root / arm / part / "trials.jsonl")
        if r["label"] == "environment"
    }
    table(
        "L2 其余规则题（去掉调度十题和本机起不来的浏览器题），每题 5 次",
        arms,
        lambda t: t not in timeline and t not in environment,
    )
    held = {
        arm: per_task(
            lines(root / arm / "heldout-rules" / "trials.jsonl"), lambda r: r["passed"]
        )
        for arm in ARMS
    }
    held_env = {
        r["id"]
        for arm in ARMS
        for r in lines(root / arm / "heldout-rules" / "trials.jsonl")
        if r["label"] == "environment"
    }
    table("独立集主动三题，每题 5 次", held, lambda t: t.startswith("held-proactive"))
    table(
        "独立集其余题（去掉浏览器），每题 5 次",
        held,
        lambda t: not t.startswith("held-proactive") and t not in held_env,
    )


def receipts(root: Path) -> None:
    print("\n```text")
    for path in (
        sorted(root.glob("*.jsonl"))
        + sorted(root.glob("*/*.jsonl"))
        + sorted(root.glob("*/*/trials.jsonl"))
    ):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        print(f"{digest}  {path.relative_to(root)}")
    print("```")


def main(root: Path) -> None:
    for arm in ARMS:
        print(f"{arm}: {(root / arm / 'commit.txt').read_text().strip()}")
    rows = proactive(root)
    journeys(rows)
    reminders(rows)
    duplicates(rows)
    routines(rows)
    l2(root)
    receipts(root)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
