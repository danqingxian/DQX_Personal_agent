"""Tables for docs/reports/M2-compaction-cost.md, read from receipts kept outside the repository.

    python evals/reports/compaction-report.py EVIDENCE

EVIDENCE holds pair/ and pair-b/ (long_chat, two commits interleaved) and cost/
(evals.compaction_cost), each split by commit: base/ before the change, head/
for rule A (half the budget counted as bytes/4) and b/ for rule B (counted in
the provider's tokens).
"""

import hashlib
import json
import sys
from pathlib import Path
from statistics import mean, median
from typing import Any

type Data = dict[str, Any]
CODE = {"base": "改前", "head": "A", "b": "B"}
STAGES = {"reply": "对话", "flush": "提取记忆", "checkpoint": "写 checkpoint"}
# The repo's default rates, at which every receipt was priced, per token.
FRESH, CACHED = 0.30 / 1e6, 0.006 / 1e6


def load(path: Path) -> Data:
    return json.loads(path.read_text())


def spread(values: list[float], form: str) -> str:
    low, mid, high = min(values), median(values), max(values)
    return f"{form.format(mid)}（{form.format(low)}–{form.format(high)}）"


def present(folder: Path) -> list[str]:
    return [code for code in CODE if (folder / code).is_dir()]


def same_script(root: Path, pair: str) -> None:
    folder = root / pair
    runs = {
        code: [load(p) for p in sorted((folder / code).glob("*/long_chat.json"))]
        for code in present(folder)
    }
    print(f"\n{pair}:")
    for code, reports in runs.items():
        hashes = {r["script_sha256"] for r in reports}
        print(f"{code}: {len(reports)} runs, script {', '.join(h[:8] for h in hashes)}")
    arms = {
        "关闭": [r["off"] for reports in runs.values() for r in reports],
        **{
            f"开启 · {CODE[code]}": [r["on"] for r in reports]
            for code, reports in runs.items()
        },
    }
    print("\n| | " + " | ".join(arms) + " |")
    print("|---|" + "---:|" * len(arms))
    rows = {
        "估算美元": (lambda a: a["usage"]["cost_usd"], "{:.4f}"),
        "缓存占比": (lambda a: a["cache_read_share"] * 100, "{:.1f}%"),
        "末轮输入": (lambda a: a["final_input_tokens"], "{:.0f}"),
        "峰值输入": (lambda a: a["peak_input_tokens"], "{:.0f}"),
        "压缩次数": (lambda a: a["compactions"], "{:.0f}"),
        "模型调用": (lambda a: a["usage"]["calls"], "{:.0f}"),
        "输出 token": (lambda a: a["usage"]["output_tokens"], "{:.0f}"),
    }
    for label, (get, form) in rows.items():
        cells = [spread([get(a) for a in arm], form) for arm in arms.values()]
        print(f"| {label} | " + " | ".join(cells) + " |")
    cells = [
        f"{sum(q['passed'] for a in arm for q in a['questions'])}/"
        f"{sum(len(a['questions']) for a in arm)}"
        for arm in arms.values()
    ]
    print("| 回忆 | " + " | ".join(cells) + " |")
    off = median(a["final_input_tokens"] for a in arms["关闭"])
    for code, reports in runs.items():
        saved = [
            1 - r["on"]["final_input_tokens"] / r["off"]["final_input_tokens"]
            for r in reports
        ]
        ratio = [
            r["on"]["usage"]["cost_usd"] / r["off"]["usage"]["cost_usd"]
            for r in reports
        ]
        print(
            f"\n{CODE[code]}: 末轮节省 {spread([s * 100 for s in saved], '{:.1f}%')}，"
            f"开启组费用是关闭组的 {spread(ratio, '{:.1f}')} 倍（关闭组末轮中位 {off:.0f}）"
        )


def stage_table(root: Path) -> None:
    print("\n| | 阶段 | 调用 | 输入 | 其中缓存 | 输出 | 美元 |")
    print("|---|---|---:|---:|---:|---:|---:|")
    for code in present(root / "cost"):
        name = CODE[code]
        reports = [
            load(p)
            for p in sorted((root / "cost" / code).glob("days4-*/compaction_cost.json"))
        ]
        for stage, label in STAGES.items():
            rows = [r["on"]["stages"][stage] for r in reports]
            cells = [
                f"{mean(row[key] for row in rows):.{digits}f}"
                for key, digits in (
                    ("calls", 1),
                    ("input_tokens", 0),
                    ("cache_read_input_tokens", 0),
                    ("output_tokens", 0),
                    ("cost_usd", 5),
                )
            ]
            print(f"| 开启 · {name} | {label} | " + " | ".join(cells) + " |")
        off = [r["off"]["usage"]["cost_usd"] for r in reports]
        print(f"| 关闭 · {name} 同批 | 合计 | | | | | {mean(off):.5f} |")


def folds(arm: Data) -> list[int]:
    return sorted({c["turn"] for c in arm["calls"] if c["stage"] == "checkpoint"})


def fresh_priced(arm: Data) -> float:
    """Cost with every cache read of the compaction calls priced as fresh input.

    Those calls carry no nonce, so runs in parallel can warm them for each other.
    """
    cached = sum(
        arm["stages"][stage]["cache_read_input_tokens"]
        for stage in ("flush", "checkpoint")
    )
    return arm["usage"]["cost_usd"] + cached * (FRESH - CACHED)


def fresh_crossover(report: Data) -> int | None:
    """The crossover turn with the compaction calls' cache reads priced as fresh."""
    extra = 0.0
    spent = []
    by_turn = report["on"]["spent_usd_by_turn"]
    for turn, cost in enumerate(by_turn, 1):
        extra += sum(
            c["cache_read_input_tokens"] * (FRESH - CACHED)
            for c in report["on"]["calls"]
            if c["turn"] == turn and c["stage"] != "reply"
        )
        spent.append(cost + extra)
    off = report["off"]["spent_usd_by_turn"]
    for start in range(len(off)):
        if all(spent[t] <= off[t] for t in range(start, len(off))):
            return start + 1
    return None


def curves(root: Path, name: str, marks: list[int]) -> None:
    reports = {
        code: load(root / "cost" / code / name / "compaction_cost.json")
        for code in CODE
        if (root / "cost" / code / name).is_dir()
    }
    print(
        f"\n{name}: "
        + "; ".join(
            f"{code} 交叉 {r['crossover_turn']}（压缩调用不计缓存 {fresh_crossover(r)}）"
            for code, r in reports.items()
        )
    )
    # The off arm does not depend on the code; the receipts agree within 0.0001.
    off = reports["base"]["off"]
    print(
        "\n| Turn | 关闭组上下文 | 关闭 | "
        + " | ".join(f"开启 · {CODE[c]}" for c in reports)
        + " |"
    )
    print("|---:|---:|---:|" + "---:|" * len(reports))
    for turn in marks:
        cells = [
            f"{r['on']['spent_usd_by_turn'][turn - 1]:.4f}" for r in reports.values()
        ]
        print(
            f"| {turn} | {off['input_tokens_by_turn'][turn - 1]} | "
            f"{off['spent_usd_by_turn'][turn - 1]:.4f} | " + " | ".join(cells) + " |"
        )
    # The last turn's input depends on whether a fold happened to land on it, so
    # also average every turn from the latest arm's first fold on.
    start = max(folds(r["on"])[0] for r in reports.values())
    print(
        f"\n| | 末轮输入 | 峰值输入 | 第 {start} 个 Turn 起平均输入 | 缓存占比 | 压缩的 Turn "
        "| 调用 | 用量缺失 | 回忆 | 美元 | 压缩调用不计缓存 |"
    )
    print("|---|---:|---:|---:|---:|---|---:|---:|---|---:|---:|")
    arms = {"关闭": off, **{f"开启 · {CODE[c]}": r["on"] for c, r in reports.items()}}
    for label, a in arms.items():
        passed = sum(q["passed"] for q in a["questions"])
        turns = folds(a) if "calls" in a and folds(a) else []
        listed = (
            "—"
            if not turns
            else ", ".join(map(str, turns))
            if len(turns) <= 8
            else f"{turns[0]} 起 {len(turns)} 个"
        )
        print(
            f"| {label} | {a['final_input_tokens']} | {a['peak_input_tokens']} | "
            f"{mean(a['input_tokens_by_turn'][start - 1 :]):.0f} | "
            f"{a['cache_read_share']:.1%} | {listed} | {a['usage']['calls']} | "
            f"{a['unknown_usage_calls']} | {passed}/4 | {a['usage']['cost_usd']:.4f} | "
            f"{fresh_priced(a):.4f} |"
        )


def repeats(root: Path, prefix: str) -> None:
    """Where the compacting arm catches up, in every repeat of one script."""
    print("\n| | 运行 | 追平的 Turn | 那时关闭组上下文 | 关闭 | 开启 | 回忆 |")
    print("|---|---|---:|---:|---:|---:|---|")
    for code, label in CODE.items():
        for path in sorted(
            (root / "cost" / code).glob(f"{prefix}*/compaction_cost.json")
        ):
            report = load(path)
            turn = report["crossover_turn"]
            context = report["off"]["input_tokens_by_turn"][turn - 1] if turn else "—"
            on = report["on"]
            passed = sum(q["passed"] for q in on["questions"])
            print(
                f"| {label} | {path.parent.name} | {turn or '—'} | {context} | "
                f"{report['off']['usage']['cost_usd']:.4f} | "
                f"{on['usage']['cost_usd']:.4f} | {passed}/4 |"
            )


def hashes(root: Path) -> None:
    print("\n```text")
    for path in sorted(root.rglob("*.json")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        print(f"{digest}  {path.relative_to(root)}")
    print("```")


def main() -> None:
    root = Path(sys.argv[1])
    same_script(root, "pair")
    same_script(root, "pair-b")
    stage_table(root)
    curves(
        root, "warm120-product", [48, 50, 54, 64, 67, 73, 84, 96, 101, 116, 120, 128]
    )
    curves(root, "cold70-product", [48, 50, 53, 55, 56, 60, 64, 67, 70, 74, 78])
    curves(root, "warm120", [12, 16, 24, 32, 48, 64, 96, 128])
    curves(root, "cold30", [8, 12, 16, 18, 20, 24, 28, 33, 38])
    repeats(root, "cold30")
    hashes(root)


if __name__ == "__main__":
    main()
