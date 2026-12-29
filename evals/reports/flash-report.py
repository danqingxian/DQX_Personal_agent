"""Tables for docs/reports/M2-flash.md, read from receipts kept outside the repository.

    python evals/reports/flash-report.py EVIDENCE

EVIDENCE holds next/ (the 12-12 deepseek-chat receipts) and flash-1221/ (this rerun).
"""

import hashlib
import json
import random
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from statistics import mean
from typing import Any

from evals.attribution import classify, reviewed
from evals.metrics import metrics
from evals.task import suite

type Data = dict[str, Any]
TASKS = {t["id"]: t for split in ("tune", "test") for t in suite("l2", split)}
HELD = {t["id"]: t for t in suite("l2", "heldout")}


def tools(t: Data) -> bool:
    return not t.get("rubric") and t["category"] not in ("browser", "proactive")


# Only the ordinary-tool group runs the same evaluation path at every commit. The
# scheduler and browser tasks moved from eval-only tools to the product in M3 and M4.
GROUPS: dict[str, Callable[[Data], bool]] = {
    "普通工具 25": tools,
    "调度 10": lambda t: t["category"] == "proactive",
    "规则题去浏览器 35": lambda t: not t.get("rubric") and t["category"] != "browser",
    "浏览器 8": lambda t: t["category"] == "browser",
    "rubric 7": lambda t: bool(t.get("rubric")),
}
ARMS = {
    "chat · eb06f837": ("next/m2-tune", "next/m2-test", "review"),
    "chat · 6ad66d45": ("next/fixes/tune-rules", "next/fixes/test-rules", ""),
    "chat · 89a4bea4": (
        "flash-1221/chat-head/tune-rules",
        "flash-1221/chat-head/test-rules",
        "",
    ),
    "flash · eb06f837": (
        "flash-1221/base-regraded/tune",
        "flash-1221/base-regraded/test",
        "classify",
    ),
    "flash · 89a4bea4": (
        "flash-1221/head/tune-rules",
        "flash-1221/head/test-rules",
        "",
    ),
}
PAIRS = [
    ("flash · eb06f837", "flash · 89a4bea4"),
    ("chat · eb06f837", "chat · 6ad66d45"),
    ("chat · 6ad66d45", "chat · 89a4bea4"),
    ("chat · eb06f837", "chat · 89a4bea4"),
]
SHORT = {"grader": "G", "environment": "E", "harness": "H", "model": "M", None: "✓"}


def load(root: Path, tune: str, test: str, mode: str) -> list[Data]:
    """Rows of both splits. review applies the committed first-round overrides, and
    classify relabels with the current attribution rules; neither changes a score."""
    rows = []
    for part in (tune, test):
        data = json.loads((root / part / "result.json").read_text())
        if mode == "review":
            reviewed(data)
        for row in data["runs"]:
            if mode == "classify" and row["label"]:
                row["label"] = classify(TASKS[row["id"]], row)
        rows += data["runs"]
    return rows


def ci(m: Data, key: str) -> str:
    x = m[key]
    return f"{x['value']:.2%}（{x['low']:.2%}–{x['high']:.2%}）"


def table(rows: list[Data], tasks: dict[str, Data], groups: dict[str, Any]) -> None:
    print(
        "| 题组 | 通过次数 | pass^1（95%） | 全过题数 | pass^5（95%） | 判分/环境/框架/模型 | 美元 |"
    )
    print("|---|---:|---:|---:|---:|---|---:|")
    for name, keep in groups.items():
        sub = [r for r in rows if keep(tasks[r["id"]])]
        if not sub:
            continue
        m = metrics(sub)
        labels = Counter(r["label"] for r in sub if r["label"])
        ids = {r["id"] for r in sub}
        full = sum(all(r["passed"] for r in sub if r["id"] == i) for i in ids)
        print(
            f"| {name} | {sum(r['passed'] for r in sub)}/{len(sub)} | {ci(m, 'pass^1')} "
            f"| {full}/{m['tasks']} | {ci(m, 'pass^k')} | {labels['grader']}/"
            f"{labels['environment']}/{labels['harness']}/{labels['model']} | {m['cost_usd']:.6f} |"
        )


def paired(a: list[Data], b: list[Data], keep: Callable[[Data], bool]) -> str:
    """Task-paired bootstrap of the difference, 1,000 draws, seed 42."""

    def per_task(rows: list[Data]) -> dict[str, list[bool]]:
        out: dict[str, list[bool]] = {}
        for r in rows:
            out.setdefault(r["id"], []).append(r["passed"])
        return out

    x, y = per_task(a), per_task(b)
    deltas = [
        (mean(y[i]) - mean(x[i]), int(all(y[i])) - int(all(x[i])))
        for i in sorted(TASKS)
        if keep(TASKS[i])
    ]
    rng = random.Random(42)
    draws = [rng.choices(deltas, k=len(deltas)) for _ in range(1000)]

    def band(column: int) -> str:
        values = sorted(mean(d[column] for d in draw) for draw in draws)
        point = mean(d[column] for d in deltas)
        return (
            f"{point * 100:+.1f}（{values[24] * 100:+.1f}，{values[974] * 100:+.1f}）"
        )

    return f"{band(0)} | {band(1)}"


def cards(rows: list[Data]) -> tuple[Counter[str], int]:
    asked: Counter[str] = Counter()
    opened = 0
    for r in rows:
        for e in r.get("events") or []:
            if e["type"] == "interaction.requested" and e["data"]["kind"] == "approval":
                asked[e["data"]["prompt"]["name"]] += 1
            if e["type"] == "tool.requested" and e["data"]["name"] == "item_open":
                opened += 1
    return asked, opened


def l2(root: Path) -> None:
    arms = {name: load(root, *spec) for name, spec in ARMS.items()}
    for name, rows in arms.items():
        print(f"\n#### {name}\n")
        table(rows, TASKS, GROUPS)
    print("\n#### 同一模型的配对差值，百分点\n")
    print("| 题组 | 对照 | Δpass^1（95%） | Δpass^5（95%） |\n|---|---|---|---|")
    for group in ("普通工具 25", "规则题去浏览器 35", "调度 10"):
        for before, after in PAIRS:
            diff = paired(arms[before], arms[after], GROUPS[group])
            print(f"| {group} | {before} → {after} | {diff} |")
    print("\n#### 审批卡片与 item_open\n")
    for name, rows in arms.items():
        asked, opened = cards(rows)
        reads = sum(asked[t] for t in ("mail_search", "mail_read", "calendar_list"))
        print(
            f"- {name}：读信、查信、查日历卡片 {reads}，item_open 请求 {opened}，全部卡片 {dict(asked.most_common())}"
        )
    print("\n#### 逐题\n")
    print("| 题目 | " + " | ".join(arms) + " |\n|---|" + "---|" * len(arms))
    for tid in sorted(TASKS):
        cells = []
        for rows in arms.values():
            batch = sorted(
                (r for r in rows if r["id"] == tid), key=lambda r: r["index"]
            )
            line = "".join(SHORT[r["label"]] for r in batch)
            cells.append(f"{sum(r['passed'] for r in batch)} {line}" if batch else "—")
        print(f"| {tid} | " + " | ".join(cells) + " |")


def heldout(root: Path) -> None:
    groups = {
        "去浏览器 18": lambda t: t["category"] != "browser",
        "普通工具 15": lambda t: t["category"] not in ("browser", "proactive"),
        "调度 3": lambda t: t["category"] == "proactive",
    }
    for name, path in (
        ("chat · d750daa9", "next/fixes/heldout"),
        ("flash · 89a4bea4", "flash-1221/head/heldout"),
    ):
        print(f"\n#### 独立集 {name}\n")
        table(
            json.loads((root / path / "result.json").read_text())["runs"], HELD, groups
        )


def long_chat(root: Path) -> None:
    print(
        "\n| 运行 | 模型 | 关闭末轮 | 开启末轮 | 末轮节省 | 开启峰值 | 压缩 | 回忆 | 开启美元 |"
    )
    print("|---|---|---:|---:|---:|---:|---:|---|---:|")
    runs = ["next/m2-longchat", "next/fixes/longchat", "flash-1221/base/longchat"]
    runs += ["flash-1221/head/longchat"] + [
        f"flash-1221/head/longchat-{i}" for i in range(2, 6)
    ]
    for path in runs:
        d = json.loads((root / path / "long_chat.json").read_text())
        off, on = d["off"], d["on"]
        recall = f"{sum(q['passed'] for q in on['questions'])}/{len(on['questions'])}"
        print(
            f"| {path} | {d['model']} | {off['final_input_tokens']} | {on['final_input_tokens']} "
            f"| {1 - on['final_input_tokens'] / off['final_input_tokens']:.1%} | {on['peak_input_tokens']} "
            f"| {on['compactions']} | {recall} | {on['usage']['cost_usd']:.6f} |"
        )


def proactive(root: Path) -> None:
    for name in ("proactive", "journey", "journey2"):
        rows = [
            json.loads(line) for line in (root / f"flash-1221/head/{name}.jsonl").open()
        ]
        passed = Counter(r["id"] for r in rows if not r["errors"])
        total = Counter(r["id"] for r in rows)
        cost = sum(r["usage"]["cost_usd"] for r in rows)
        listed = ", ".join(f"{k} {passed[k]}/{total[k]}" for k in sorted(total))
        print(f"- {name}：{listed}；估算 {cost:.6f} 美元")


def digests(root: Path) -> None:
    files = sorted(
        p
        for p in (root / "flash-1221").rglob("*")
        if p.is_file()
        and p.suffix in (".json", ".jsonl")
        and "smoke" not in p.parts[-2]
    )
    for path in files:
        print(hashlib.sha256(path.read_bytes()).hexdigest(), path.relative_to(root))


if __name__ == "__main__":
    evidence = Path(sys.argv[1])
    l2(evidence)
    heldout(evidence)
    long_chat(evidence)
    proactive(evidence)
    digests(evidence)
