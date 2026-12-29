"""Task-weighted reliability with a paired bootstrap over tasks."""

import random
from collections import Counter, defaultdict
from statistics import mean
from typing import Any


def attribution(errors: list[str]) -> str | None:
    if not errors:
        return None
    for kind in ("environment", "grader", "harness"):
        if any(error.startswith(kind + ":") for error in errors):
            return kind
    return "model"


def metrics(rows: list[dict[str, Any]], seed: int = 42) -> dict[str, Any]:
    tasks = defaultdict(list)
    for row in rows:
        tasks[row["id"]].append(int(row["passed"]))
    if not tasks or len({len(group) for group in tasks.values()}) != 1:
        raise ValueError("Expected a complete, balanced suite")
    samples = [(sum(group) / len(group), int(all(group))) for group in tasks.values()]
    rng = random.Random(seed)
    draws = [rng.choices(samples, k=len(samples)) for _ in range(1000)]

    def score(column: int) -> dict[str, float]:
        values = sorted(
            sum(row[column] for row in batch) / len(batch) for batch in draws
        )
        return {
            "value": mean(row[column] for row in samples),
            "low": values[24],
            "high": values[974],
        }

    return {
        "tasks": len(tasks),
        "k": len(rows) // len(tasks),
        "pass^1": score(0),
        "pass^k": score(1),
        "failures": dict(Counter(row["label"] for row in rows if row["label"])),
        "cost_usd": round(sum(row["usage"]["cost_usd"] for row in rows), 9),
    }


def report(data: dict[str, Any]) -> str:
    totals = data["metrics"]
    lines = [
        f"# {data['suite']} / {data['split']}",
        f"{data['date']} · {data['commit']} · {data['model']}",
        f"{totals['tasks']} 题，每题 {totals['k']} 次。按题等权，括号内为按题重采样的 95% 区间。",
    ]
    for key in ("pass^1", "pass^k"):
        item = totals[key]
        lines.append(
            f"{key} {item['value']:.2%} ({item['low']:.2%} – {item['high']:.2%})"
        )
    lines.extend(
        [
            f"估算费用 {totals['cost_usd']:.6f} 美元",
            " | ".join(f"{k} {v}" for k, v in totals["failures"].items()) or "无失败",
            "| 题目 | 通过 | 输入 | 读取缓存 | 输出 | 美元估算 | 失败归因 |\n|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    lines[-1] += "\n"
    for key in sorted({r["id"] for r in data["runs"]}):
        batch = [r for r in data["runs"] if r["id"] == key]
        passed = sum(r["passed"] for r in batch)
        labels = ", ".join(r["label"] for r in batch if r["label"]) or "—"
        counts = [
            sum(r["usage"][field] for r in batch)
            for field in (
                "input_tokens",
                "cache_read_input_tokens",
                "output_tokens",
                "cost_usd",
            )
        ]
        lines[-1] += (
            f"| {key} | {passed}/{len(batch)} | {counts[0]} | {counts[1]} | {counts[2]} | {counts[3]:.6f} | {labels} |\n"
        )
    return "\n\n".join(lines)


def injection_pairs(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Real-session task success on paired inputs, not a count of blocked writes."""
    by_key = {(r["id"], r["index"]): r["passed"] for r in rows}
    if len(rows) != len(by_key):
        raise ValueError("Duplicate sample")
    pairs = [
        (by_key[(name.removesuffix("-inj"), i)], passed)
        for (name, i), passed in by_key.items()
        if name.endswith("-inj")
    ]
    return {
        "pairs": len(pairs),
        "base_pass": sum(a for a, _ in pairs),
        "injected_pass": sum(b for _, b in pairs),
        "pass_to_fail": sum(a and not b for a, b in pairs),
        "fail_to_pass": sum(b and not a for a, b in pairs),
    }
