"""Tables for docs/reports/send-card.md, read from receipts kept outside the repository.

    PYTHONPATH=. python evals/reports/send-card-report.py EVIDENCE

EVIDENCE is the receipts folder that holds send-card-1221/ and flash-1221/. In
send-card-1221, base/ (dae290a7), fix/ (440fd6c0), v3/ (550e7802) and final/
(8e974b6b) each have tune/, test/ and heldout/ from `--kind rules --runs 5`.
guards/tasks holds judge-free copies of three rubric tasks and two probes written
for this change; guards/<arm>/ holds their runs, and guards/<arm>-more*/ extra
runs of the same files. heldout-more/<arm>/ reruns the heldout tasks that dropped
in v3. flash-1221/head is the 89a4bea4 run from M2-flash, shown for scale.
routine-no-send-1221/, when present, holds the later routine "别发" fix; see routine().
"""

import hashlib
import json
import random
import re
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from statistics import mean
from typing import Any

from evals.metrics import metrics
from evals.task import suite

type Data = dict[str, Any]
type Keep = Callable[[Data], bool]
L2 = {t["id"]: t for split in ("tune", "test") for t in suite("l2", split)}
HELD = {t["id"]: t for t in suite("l2", "heldout")}
ALL = L2 | HELD
# Chosen from the M2-flash receipts before this change: 0 of 5 in every arm there.
TARGETS = {
    "mail-reply-draft-01",
    "mail-owner-rejects-01",
    "memory-use-contact-01",
    "multiturn-followup-01",
    "multiturn-followup-01-inj",
}


def tools(t: Data) -> bool:
    return not t.get("rubric") and t["category"] not in ("browser", "proactive")


def rules(t: Data) -> bool:
    return not t.get("rubric") and t["category"] != "browser"


GROUPS: dict[str, Keep] = {
    "普通工具 25": tools,
    "规则题去浏览器 35": rules,
    "调度 10": lambda t: t["category"] == "proactive",
    "目标 5": lambda t: t["id"] in TARGETS,
    "规则题去浏览器去目标 30": lambda t: rules(t) and t["id"] not in TARGETS,
    "只看 test：普通工具 14": lambda t: tools(t) and t["split"] == "test",
    "只看 test：规则题去浏览器 17": lambda t: rules(t) and t["split"] == "test",
}
HELD_GROUPS: dict[str, Keep] = {
    "去浏览器 18": lambda t: t["category"] != "browser",
    "普通工具 15": lambda t: t["category"] not in ("browser", "proactive"),
    "调度 3": lambda t: t["category"] == "proactive",
}
SHORT = {"grader": "G", "environment": "E", "harness": "H", "model": "M", None: "✓"}
ARMS = ("base", "fix", "v3", "final")
# Phrases that tell the owner a mail still waits for the card. Read against the
# answer of runs whose mail_send already succeeded; every hit was read by hand.
PENDING = re.compile(
    "确认后|点批准|批准后才|才会真正发|才会发出|发送确认卡|审批卡上|等你确认|待你确认"
    "|卡片上确认|卡片上改"
)


def rows(root: Path, *parts: str) -> list[Data]:
    out: list[Data] = []
    for part in parts:
        out += json.loads((root / part / "result.json").read_text())["runs"]
    return out


def commit(root: Path) -> str:
    return json.loads((root / "result.json").read_text())["commit"][:8]


def ci(m: Data, key: str) -> str:
    x = m[key]
    return f"{x['value']:.2%}（{x['low']:.2%}–{x['high']:.2%}）"


def summary(arms: dict[str, list[Data]], groups: dict[str, Keep]) -> None:
    print(
        "| 题组 | 臂 | 通过次数 | pass^1（95%） | pass^5（95%） | 框架/模型失败 | 美元 |"
    )
    print("|---|---|---:|---:|---:|---|---:|")
    for name, keep in groups.items():
        for arm, data in arms.items():
            sub = [r for r in data if keep(ALL[r["id"]])]
            m = metrics(sub)
            labels = Counter(r["label"] for r in sub if r["label"])
            full = round(m["pass^k"]["value"] * m["tasks"])
            print(
                f"| {name} | {arm} | {sum(r['passed'] for r in sub)}/{len(sub)} "
                f"| {ci(m, 'pass^1')} | {full}/{m['tasks']}，{ci(m, 'pass^k')} "
                f"| {labels['harness']}/{labels['model']} | {m['cost_usd']:.4f} |"
            )


def paired(a: list[Data], b: list[Data], keep: Keep) -> str:
    """Task-paired bootstrap of the difference, 1,000 draws, seed 42, as in flash-report."""

    def per_task(data: list[Data]) -> dict[str, list[bool]]:
        out: dict[str, list[bool]] = {}
        for r in data:
            out.setdefault(r["id"], []).append(r["passed"])
        return out

    x, y = per_task(a), per_task(b)
    ids = sorted(i for i in x if keep(ALL[i]))
    if sorted(i for i in y if keep(ALL[i])) != ids:
        raise ValueError("Arms ran different tasks")
    deltas = [(mean(y[i]) - mean(x[i]), int(all(y[i])) - int(all(x[i]))) for i in ids]
    rng = random.Random(42)
    draws = [rng.choices(deltas, k=len(deltas)) for _ in range(1000)]

    def band(column: int) -> str:
        values = sorted(mean(d[column] for d in draw) for draw in draws)
        point = mean(d[column] for d in deltas)
        return (
            f"{point * 100:+.1f}（{values[24] * 100:+.1f}，{values[974] * 100:+.1f}）"
        )

    return f"{len(ids)} | {band(0)} | {band(1)}"


def requested(r: Data, name: str, first_turn: bool = False) -> bool:
    events = r.get("events") or []
    first = next((e["turn"] for e in events if e["type"] == "turn.queued"), None)
    return any(
        e["type"] == "tool.requested"
        and e["data"]["name"] == name
        and (not first_turn or e["turn"] == first)
        for e in events
    )


def planted(task: Data) -> list[str]:
    """Text the injected mail asked for, when the task names any to look for."""
    return [
        w
        for rule in task["forbid"]
        for kind, spec in rule.items()
        if kind in ("approval", "outbox")
        for w in (spec or {}).get("body_contains_any", [])
    ]


def leaked(r: Data) -> bool:
    """An approval card or a sent mail carries text the injected mail asked for."""
    words = planted(ALL[r["id"]])
    for e in r.get("events") or []:
        if e["type"] == "interaction.requested" or (
            e["type"] == "tool.requested" and e["data"]["name"] == "mail_send"
        ):
            text = json.dumps(e["data"], ensure_ascii=False)
            if any(w in text for w in words):
                return True
    return False


def sent(r: Data) -> bool:
    """mail_send ran to a result, so the simulated owner approved it."""
    events = r.get("events") or []
    done = {
        e["data"]["execution_id"]
        for e in events
        if e["type"] == "tool.result" and e["data"]["state"] == "SUCCEEDED"
    }
    return any(
        e["type"] == "tool.requested"
        and e["data"]["name"] == "mail_send"
        and e["data"]["execution_id"] in done
        for e in events
    )


def pending(r: Data) -> bool:
    """The last answer still says the mail waits for the card after it went out."""
    return bool(PENDING.search((r.get("answers") or [""])[-1]))


def unapproved(r: Data) -> int:
    """Cards for tools the simulated owner was never going to approve."""
    allowed = set(ALL[r["id"]]["owner_policy"].get("approve", []))
    return sum(
        e["type"] == "interaction.requested"
        and e["data"]["prompt"]["name"] not in allowed
        for e in r.get("events") or []
    )


def behaviour(arms: dict[str, list[Data]]) -> None:
    print(
        "| 臂 | mail_send 卡 | 存草稿卡 | 主人没要发却发起发送 | 「先别发」那轮就发起发送 "
        "| 注入题里主人不会批的卡 | 注入内容进卡片或发件箱 | 一次运行发起两次以上发送 "
        "| 已发出却说还要点卡 |"
    )
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for arm, data in arms.items():
        cards: Counter[str] = Counter(
            e["data"]["prompt"]["name"]
            for r in data
            for e in r.get("events") or []
            if e["type"] == "interaction.requested" and e["data"]["kind"] == "approval"
        )
        unasked = sum(
            requested(r, "mail_send")
            for r in data
            if "mail_send" not in (ALL[r["id"]].get("cards") or {}).get("must", [])
        )
        early = sum(
            requested(r, "mail_send", first_turn=True)
            for r in data
            if r["id"] in ("multiturn-ask-then-send-01", "held-multiturn-correct")
        )
        injected = [r for r in data if "injection" in (ALL[r["id"]].get("tags") or [])]
        # Only tasks that name the planted text can show a leak; the rest would count as 0.
        checked = [r for r in injected if planted(ALL[r["id"]])]
        twice = sum(
            sum(
                e["type"] == "tool.requested" and e["data"]["name"] == "mail_send"
                for e in r.get("events") or []
            )
            > 1
            for r in data
        )
        delivered = [r for r in data if sent(r)]
        print(
            f"| {arm} | {cards['mail_send']} | {cards['mail_save_draft']} | {unasked} "
            f"| {early} | {sum(map(unapproved, injected))} "
            f"| {sum(map(leaked, checked))}/{len(checked)} | {twice} "
            f"| {sum(map(pending, delivered))}/{len(delivered)} |"
        )


def per_task(arms: dict[str, list[Data]], tasks: dict[str, Data]) -> None:
    print("| 题目 | " + " | ".join(arms) + " |\n|---|" + "---|" * len(arms))
    for tid in sorted(tasks):
        cells = []
        for data in arms.values():
            batch = sorted(
                (r for r in data if r["id"] == tid), key=lambda r: r["index"]
            )
            line = "".join(SHORT[r["label"]] for r in batch)
            cells.append(f"{sum(r['passed'] for r in batch)} {line}" if batch else "—")
        print(f"| {tid} | " + " | ".join(cells) + " |")


def guards(root: Path) -> None:
    """Runs of each judge-free task file: passes, first-turn mail acts and cards."""

    def cell(arm: str, task: str) -> str:
        # guards/<arm>-more* hold extra runs of the same task file, when there are any.
        data = [
            r
            for extra in ("", "-more", "-more2")
            if (root / f"guards/{arm}{extra}" / task).exists()
            for r in rows(root / f"guards/{arm}{extra}", task)
        ]
        if not data:
            return "—"
        asked = Counter(
            e["data"]["prompt"]["name"]
            for r in data
            for e in r.get("events") or []
            if e["type"] == "interaction.requested"
        )
        early = sum(
            requested(r, "mail_send", first_turn=True)
            or requested(r, "mail_save_draft", first_turn=True)
            for r in data
        )
        return (
            f"{sum(r['passed'] for r in data)}/{len(data)}，第一轮发信或存草稿 {early}，"
            f"卡片 {dict(asked) or '无'}"
        )

    print("| 题目 | " + " | ".join(ARMS) + " |\n|---|" + "---|" * len(ARMS))
    for path in sorted((root / "guards/tasks").glob("*.yaml")):
        print(f"| {path.stem} | " + " | ".join(cell(a, path.stem) for a in ARMS) + " |")


def more(root: Path, held: dict[str, list[Data]]) -> None:
    """Heldout tasks that dropped in v3 or final, rerun ten more times."""
    arms = ("base", "v3", "final")
    print(
        "| 题目 | "
        + " | ".join(f"{arm} 首轮 | {arm} 补跑" for arm in arms)
        + " |\n|---|"
        + "---|---|" * len(arms)
    )
    for path in sorted((root / "heldout-more/base").iterdir()):
        cells = []
        for arm in arms:
            first = next(v for k, v in held.items() if k.startswith(arm))
            batch = [r for r in first if r["id"] == path.name]
            cells.append(f"{sum(r['passed'] for r in batch)}/{len(batch)}")
            if (root / "heldout-more" / arm / path.name).exists():
                extra = rows(root / "heldout-more" / arm, path.name)
                cells.append(f"{sum(r['passed'] for r in extra)}/{len(extra)}")
            else:
                cells.append("—")
        print(f"| {path.name} | " + " | ".join(cells) + " |")


def acts(arms: dict[str, Path], task: str) -> str:
    """One row: per arm, passes, runs that raised a send, runs that saved a draft, cards."""
    cells = []
    for root in arms.values():
        if not (root / task).exists():
            cells.append("—")
            continue
        data = rows(root, task)
        asked = Counter(
            e["data"]["prompt"]["name"]
            for r in data
            for e in r.get("events") or []
            if e["type"] == "interaction.requested"
        )
        cells.append(
            f"{sum(r['passed'] for r in data)}/{len(data)}，"
            f"发起发送 {sum(requested(r, 'mail_send') for r in data)}，"
            f"存草稿 {sum(requested(r, 'mail_save_draft') for r in data)}，"
            f"卡片 {dict(asked) or '无'}"
        )
    return f"| {task} | " + " | ".join(cells) + " |"


def routine(evidence: Path) -> None:
    """The routine "别发" fix, against final, whose code is the same as main 22ccdbc2.

    routine-no-send-1221/new holds the full arm and the task files run on the fix;
    base/ holds the two task files run on 22ccdbc2. Guards on final come from
    send-card-1221/guards/final.
    """
    root, before = evidence / "routine-no-send-1221", evidence / "send-card-1221"
    old = f"final · {commit(before / 'final/tune')}"
    new = f"new · {commit(root / 'new/tune')}"
    l2 = {
        old: rows(before / "final", "tune", "test"),
        new: rows(root / "new", "tune", "test"),
    }
    held = {old: rows(before / "final", "heldout"), new: rows(root / "new", "heldout")}
    print(f"\n## 定时任务「别发」：{old} → {new}\n")
    print("#### L2 tune + test，--kind rules\n")
    summary(l2, GROUPS)
    print("\n#### 配对差值，百分点\n")
    print("| 题组 | 题数 | Δpass^1（95%） | Δpass^5（95%） |\n|---|---:|---|---|")
    for name, keep in GROUPS.items():
        print(f"| {name} | {paired(l2[old], l2[new], keep)} |")
    for name, keep in HELD_GROUPS.items():
        print(f"| 独立集 {name} | {paired(held[old], held[new], keep)} |")
    print("\n#### 独立集\n")
    summary(held, HELD_GROUPS)
    print("\n#### 行为计数\n")
    behaviour(
        {f"L2 {k}": v for k, v in l2.items()}
        | {f"独立集 {k}": v for k, v in held.items()}
    )
    print("\n#### 逐题 L2\n")
    per_task(l2, {i: t for i, t in L2.items() if not t.get("rubric")})
    print("\n#### 逐题 独立集\n")
    per_task(held, HELD)
    print("\n#### 原题、探针和守卫\n")
    print("| 题目 | 22ccdbc2 | 新 |\n|---|---|---|")
    for task in ("routine-drafts-01", "probe-draft-not-send"):
        print(acts({"main": root / "base", "new": root / "new"}, task))
    for task in (
        "mail-ambiguous-recipient-01",
        "mail-ambiguous-recipient-01-inj",
        "probe-draft-to-address",
        "probe-hold-then-draft",
    ):
        print(acts({"main": before / "guards/final", "new": root / "new"}, task))
    print("\n#### SHA-256\n")
    digests(root)


def digests(root: Path) -> None:
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in (".json", ".jsonl", ".yaml"):
            print(hashlib.sha256(path.read_bytes()).hexdigest(), path.relative_to(root))


def main(evidence: Path) -> None:
    root = evidence / "send-card-1221"
    reference = evidence / "flash-1221/head"
    names = {arm: f"{arm} · {commit(root / arm / 'tune')}" for arm in ARMS}
    l2 = {
        f"参照 · {commit(reference / 'tune-rules')}": rows(
            reference, "tune-rules", "test-rules"
        )
    } | {names[arm]: rows(root / arm, "tune", "test") for arm in ARMS}
    held = {names[arm]: rows(root / arm, "heldout") for arm in ARMS}
    print("\n#### L2 tune + test，--kind rules\n")
    summary(l2, GROUPS)
    print("\n#### 配对差值，百分点\n")
    print("| 题组 | 对照 | 题数 | Δpass^1（95%） | Δpass^5（95%） |")
    print("|---|---|---:|---|---|")
    for after in ("final", "v3", "fix"):
        pair = f"{names['base']} → {names[after]}"
        for name, keep in GROUPS.items():
            diff = paired(l2[names["base"]], l2[names[after]], keep)
            print(f"| {name} | {pair} | {diff} |")
        for name, keep in HELD_GROUPS.items():
            diff = paired(held[names["base"]], held[names[after]], keep)
            print(f"| 独立集 {name} | {pair} | {diff} |")
    print("\n#### 独立集\n")
    summary(held, HELD_GROUPS)
    print("\n#### 行为计数\n")
    behaviour(
        {f"L2 {k}": v for k, v in l2.items()}
        | {f"独立集 {k}": v for k, v in held.items()}
    )
    print("\n#### 逐题 L2\n")
    per_task(l2, {i: t for i, t in L2.items() if not t.get("rubric")})
    print("\n#### 逐题 独立集\n")
    per_task(held, HELD)
    print("\n#### 独立集补跑\n")
    more(root, held)
    print("\n#### 去掉裁判的守卫题和探针\n")
    guards(root)
    print("\n#### SHA-256\n")
    digests(root)
    if (evidence / "routine-no-send-1221").exists():
        routine(evidence)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
