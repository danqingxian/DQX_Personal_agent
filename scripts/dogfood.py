#!/usr/bin/env python3
"""Review main-session activity or export a private eval draft from a running DQX."""

import argparse
import html
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import quote

import httpx
import yaml

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dqx.harness.usage import total
from dqx.runtime.types import Event, TurnStatus, is_open
from evals.from_trace import draft_from_events

type Data = dict[str, Any]
type Candidates = dict[str, set[str]]
SESSION = "/api/sessions/main"
STUCK_SECONDS = 3600


def _events(http: httpx.Client, stop: int) -> Iterator[Event]:
    # One session cursor covers all threads, including items and delegated work.
    cursor = 0
    while cursor < stop:
        after = cursor
        with http.stream(
            "GET",
            SESSION + "/events",
            params={"after": after},
            headers={"Accept": "text/event-stream"},
        ) as response:
            response.raise_for_status()
            frame = None
            for line in response.iter_lines():
                if line.startswith("id:"):
                    frame = int(line[3:])
                elif line.startswith("data:") and frame is not None:
                    event = Event(**json.loads(line[5:]))
                    if event.id != frame or not cursor < frame <= stop:
                        raise SystemExit("Inconsistent event cursor. No output saved.")
                    cursor, frame = frame, None
                    yield event
                    if cursor == stop:
                        return
        if cursor == after:
            raise SystemExit(
                "Stream ended before the snapshot cursor. No output saved."
            )


def _utc(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _table(headers: tuple[str, ...], rows: Iterable[tuple[object, ...]]) -> str:
    def cell(value: object) -> str:
        text = html.escape(str(value), quote=False)
        return " ".join(re.sub(r"([\\|\[\]*`])", r"\\\1", text).splitlines())

    def row(values: Iterable[object]) -> str:
        return "| " + " | ".join(map(cell, values)) + " |"

    return "\n".join([row(headers), row(["---"] * len(headers)), *map(row, rows)])


def _turns(
    snapshot: Data,
    events: list[Event],
    since: float,
    now: float,
    candidates: Candidates,
) -> str:
    turns: dict[str, Data] = {}
    runs: dict[str, int] = {}
    running: set[str] = set()
    restarts: Counter[str] = Counter()
    items: dict[str, Event] = {}
    for event in events:
        turn, data = event.turn, event.data
        if event.type == "item.updated":
            previous = items.get(data["id"])
            items[data["id"]] = event
            # Owner edits are unscoped. Attribute only edits of the immediately
            # preceding agent revision, not lifecycle changes such as pausing.
            if (
                not turn
                and event.at >= since
                and previous
                and previous.turn
                and any(data[k] != previous.data[k] for k in ("title", "state"))
            ):
                candidates[previous.turn].add("owner overrode (item edit)")
        if not turn:
            continue
        terminal = event.type in ("turn.succeeded", "turn.cancelled", "turn.failed")
        if event.type == "turn.started":
            # A new claim can replace an unreleased run only after lease expiry.
            if turn in running:
                restarts[turn] += 1
            running.add(turn)
            runs[turn] = data["run"]
        elif terminal or event.type in ("turn.waiting", "run.interrupted"):
            running.discard(turn)
            if event.type == "run.interrupted":
                restarts[turn] += 1
        if event.at < since:
            continue
        if terminal:
            turns[turn] = {
                "status": event.type.split(".")[1].upper(),
                "thread": event.thread,
                "runs": runs.get(turn, 0),
                "error": data.get("error"),
                "updated_at": event.at,
            }
        if event.type == "signal.received" and data["kind"] in ("steer", "cancel"):
            candidates[turn].add(f"owner overrode ({data['kind']})")

    # Include outstanding work even if nothing happened to it during this window.
    for turn in snapshot["turns"]:
        if is_open(turn["status"]) or turn["updated_at"] >= since:
            turns[turn["id"]] = turn

    counts = Counter(t["status"] for t in turns.values())
    summary = _table(("Status", "Count"), ((s, counts[s]) for s in TurnStatus))
    rows = []
    for key, t in turns.items():
        count = restarts[key]
        notes = []
        if error := t.get("error"):
            notes.append(f"{error['code']}: {error['message']}")
            candidates[key].add("failed")
        if count:
            candidates[key].add("restart")
        age = now - t["updated_at"]
        if is_open(t["status"]) and age > STUCK_SECONDS:
            wait = (t.get("wait") or {}).get("kind", "")
            notes.append(f"stuck {age / 3600:.1f}h {wait}".strip())
            candidates[key].add("stuck")
        if notes or t["runs"] > 1 or count:
            rows.append(
                (key, t["thread"], t["status"], t["runs"], count, " · ".join(notes))
            )
    headers = ("Turn", "Thread", "Status", "Runs", "Restarts", "Detail")
    return summary + "\n\n" + _table(headers, rows)


def _tools(
    events: list[Event], since: float, now: float, candidates: Candidates
) -> str:
    names: dict[str, str] = {}
    approvals: dict[str, Event] = {}
    resolved: dict[str, Event] = {}
    issues = []
    for e in events:
        data = e.data
        if e.type == "tool.requested":
            names[data["execution_id"]] = data["name"]
        elif e.type == "interaction.requested" and data["kind"] == "approval":
            approvals[data["id"]] = e
        elif e.type == "interaction.resolved":
            resolved[data["id"]] = e
        elif e.type in ("tool.unknown", "tool.result") and e.at >= since and e.turn:
            state, key = data["state"], data["execution_id"]
            result = data.get("result") or {}
            if state in ("UNKNOWN", "DENIED"):
                candidates[e.turn].add(state.lower())
            elif state != "FAILED" and not result.get("is_error"):
                continue
            issues.append(
                (e.turn, names.get(key, key), key, state, result.get("content", ""))
            )

    answers = []
    for key, request in approvals.items():
        answer = resolved.get(key)
        if answer and answer.at < since:
            continue
        decision, end = "pending", now
        if answer:
            data, end = answer.data, answer.at
            if data.get("expired"):
                decision = "expired"
            elif data.get("cancelled"):
                decision = "cancelled"
            else:
                decision = data["answer"]["decision"]
            if decision in ("deny", "expired") and request.turn:
                candidates[request.turn].add("denied")
        answers.append(
            (
                request.turn,
                request.data["prompt"]["name"],
                key,
                decision,
                f"{end - request.at:.0f}s",
            )
        )
    return (
        _table(("Turn", "Tool", "Execution", "Outcome", "Error"), issues)
        + "\n\n"
        + _table(("Turn", "Approval for", "Interaction", "Decision", "Wait"), answers)
    )


def _items(snapshot: Data) -> str:
    rows = []
    for item in snapshot["items"]:
        if item["status"] != "open":
            continue
        key, state = item["id"], item["state"]
        waits = [
            str(state[k])
            for k in ("waiting_for", "waiting", "wait_for", "waiting_on", "wait")
            if state.get(k)
        ]
        conditions = []
        wakes = []
        for t in snapshot["turns"]:
            if t["thread"] == item["thread"] and is_open(t["status"]):
                wait = t.get("wait") or {}
                conditions.append(f"{t['id']} {wait.get('kind', t['status'])}")
                if wait.get("deadline"):
                    wakes.append(wait["deadline"])
        for timer in snapshot["timers"]:
            if timer["item"] == key:
                conditions.append("timer " + timer["input"])
                wakes.append(timer["due_at"])
        next_wake = [_utc(min(wakes))] if wakes else []
        watches = [w for w in snapshot["watches"] if w["item"] == key]
        if watches:
            # A poll may advance silently. Only a match wakes the item.
            next_wake.append("on match")
        for watch in watches:
            source = watch["source"]
            conditions.append(
                f"watch {source.get('prompt') or source['kind']} every {watch['interval']}s"
            )
        step = state.get("next_step") or state.get("next_action")
        rows.append(
            (
                key,
                item["title"],
                state.get("stage", "—"),
                " · ".join(waits + conditions) or "—",
                " or ".join(next_wake) or "—",
                step or ("—" if conditions else "no next step"),
            )
        )
    return _table(
        ("Item", "Title", "Stage", "Waiting for", "Next wake", "Next step"), rows
    )


def _share(part: int, whole: int) -> str:
    return f"{part / whole:.1%}" if whole else "—"


def _notifications(snapshot: Data, events: list[Event], since: float) -> str:
    sent = {e.data["id"]: e.at for e in events if e.type == "notify.delivered"}
    feedback = {
        e.data["id"] for e in events if e.type == "notify.feedback" and e.at >= since
    }
    rows = []
    useful = delivered = 0
    for data in snapshot["notifications"]:
        key, reaction = data["id"], data["reaction"]
        if sent[key] >= since:
            delivered += 1
            useful += reaction == "useful"
        elif key not in feedback:
            continue
        # An "ignored" reaction arrives a day after delivery, outside a daily cohort.
        rows.append(
            (_utc(sent[key]), data["title"], data["summary"], reaction or "pending")
        )
    return _table(("Delivered", "Title", "Summary", "Reaction"), rows) + (
        f"\n\nAdoption for deliveries in this period (useful / delivered) · {useful}/{delivered} · {_share(useful, delivered)}"
    )


def _usage(events: list[Event], since: float) -> str:
    usage = total(e.data for e in events if e.type == "model.called" and e.at >= since)
    inputs = usage["input_tokens"]
    return _table(
        (
            "Model calls",
            "Input tokens",
            "Output tokens",
            "Cache read share",
            "Estimated USD",
        ),
        [
            (
                usage["calls"],
                inputs,
                usage["output_tokens"],
                _share(usage["cache_read_input_tokens"], inputs),
                f"{usage['cost_usd']:.12f}".rstrip("0").rstrip("."),
            )
        ],
    )


def _review(http: httpx.Client, snapshot: Data, since: float, now: float) -> str:
    topics = (
        "turn.",
        "run.",
        "signal.",
        "tool.",
        "interaction.",
        "model.",
        "notify.",
        "item.",
    )
    events = [e for e in _events(http, snapshot["cursor"]) if e.type.startswith(topics)]
    candidates: Candidates = defaultdict(set)
    turns = _turns(snapshot, events, since, now, candidates)
    tools = _tools(events, since, now, candidates)
    reasons = ((k, ", ".join(sorted(v))) for k, v in candidates.items())
    return f"""# DQX review

main · {_utc(since)} – {_utc(now)} · cursor {snapshot["cursor"]}

## Turns

Closed in the period and all open Turns. Stuck after {STUCK_SECONDS // 60} min in the current state.
Restarts count interrupted runs, including those reclaimed after lease expiry. Resuming a wait adds only a run.

{turns}

## Tools

{tools}

## Items

{_items(snapshot)}

## Notifications and feedback

{_notifications(snapshot, events, since)}

## Usage

{_usage(events, since)}

## Candidates

Steers, cancellations and item edits indicate possible overrides. Check the original input.

{_table(("Turn", "Reasons"), reasons)}
"""


_EMAIL = re.compile(r"(?<![\w.+%-])[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}")
_PHONE = re.compile(
    r"(?<![0-9A-Za-z])(?!\d{4}-\d\d-\d\d)(?:\+|\()?\d(?:[ ().-]*\d){6,14}(?![0-9A-Za-z])"
)
_NAME = re.compile(
    r"(?i:\b(?:name(?: is)?|call me|(?:owner|user)(?: is|(?=[:：]))|contact|recruiter)\b|"
    r"姓名[是为]?|名字[是叫]?|我叫|叫我|主人叫|用户叫|联系人|中文名|英文名)"
    r"""\s*[:：=]?\s*["'“]?([\u3400-\u9fff]{2,4}|[A-Za-z][A-Za-z'-]+(?: +[A-Z][a-zA-Z'-]+){0,3})"""
)


def _redact(task: Data, memories: list[Data]) -> None:
    names = {m[1] for entry in memories for m in _NAME.finditer(entry["text"])}
    for entry in memories:
        names.update(re.findall(r"\b[A-Z][a-z]+(?: [A-Z][a-z]+){1,3}\b", entry["text"]))
    pattern = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    personal = (
        re.compile(rf"(?<![a-z])(?:{pattern})(?![a-z])", re.IGNORECASE)
        if names
        else None
    )

    def scrub(value: object) -> object:
        if isinstance(value, list):
            return [scrub(v) for v in value]
        if isinstance(value, dict):
            return {scrub(k): scrub(v) for k, v in value.items()}
        if isinstance(value, str):
            text = _PHONE.sub("[PHONE]", _EMAIL.sub("[EMAIL]", value))
            return personal.sub("[NAME]", text) if personal else text
        return value

    task["owner"] = scrub(task["owner"])
    for call in task["fixtures"]["replay"]:
        call["arguments"] = scrub(call["arguments"])
        call["result"] = scrub(call["result"])


def _export(http: httpx.Client, snapshot: Data, turn: str, redact: bool) -> str:
    events = [e for e in _events(http, snapshot["cursor"]) if e.turn == turn]
    try:
        task = draft_from_events(turn, events)
    except ValueError:
        raise SystemExit("No recorded input for that Turn in session main.") from None
    if redact:
        bots = {t["id"]: t["bot"] for t in snapshot["threads"]}
        memories = []
        for bot in (bots.get(events[0].thread), "shared"):
            response = http.get("/api/memories", params={"bot": bot} if bot else {})
            memories.extend(response.raise_for_status().json()["memories"])
        _redact(task, memories)
    return yaml.safe_dump(task, allow_unicode=True, sort_keys=False)


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--url", help="DQX base URL (default http://localhost:18792)")
    common.add_argument("--token-env", help="token variable (default DQX_TOKEN)")
    common.add_argument(
        "--out",
        type=Path,
        help="private directory outside Git (default ~/.dqx-dogfood/reports/)",
    )
    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    commands = parser.add_subparsers(dest="command", required=True)
    review = commands.add_parser("review", parents=[common])
    review.add_argument("--since", type=float, default=24, metavar="HOURS")
    export = commands.add_parser("export", parents=[common])
    export.add_argument("turn")
    export.add_argument(
        "--redact",
        action="store_true",
        help="best-effort email, phone and memory name removal. Review before sharing.",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> None:
    """Save a private report or draft and print only its path."""
    parser = _parser()
    args = parser.parse_args(argv)
    token = os.getenv(getattr(args, "token_env", "DQX_TOKEN"))
    if not token:
        parser.error("Missing DQX token. Set DQX_TOKEN or use --token-env.")
    if args.command == "review" and not (0 < args.since < math.inf):
        parser.error("--since must be a positive number of hours")
    try:
        out = (
            getattr(args, "out", Path("~/.dqx-dogfood/reports")).expanduser().resolve()
        )
        if any((p / ".git").exists() for p in (out, *out.parents)):
            parser.error("Choose an --out outside the git work tree")
        with httpx.Client(
            base_url=getattr(args, "url", "http://localhost:18792"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            trust_env=False,
            transport=transport,
        ) as http:
            snapshot = http.get(SESSION + "/snapshot").raise_for_status().json()
            snapshot.pop("messages", None)
            if args.command == "review":
                now = clock()
                text = _review(http, snapshot, now - args.since * 3600, now)
                prefix = datetime.fromtimestamp(now, UTC).strftime(
                    "review-%Y%m%d-%H%M%S-"
                )
                suffix = ".md"
            else:
                text = _export(http, snapshot, args.turn, args.redact)
                prefix, suffix = f"trace-{quote(args.turn, safe='')}-", ".yaml"
        if token in str(out / prefix):
            parser.error("Output path would expose the token")
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=out,
            prefix=prefix,
            suffix=suffix,
            delete=False,
        ) as output:
            output.write(text.replace(token, "REDACTED"))
        print(output.name)
    except httpx.HTTPStatusError as exc:
        parser.error(f"DQX returned HTTP {exc.response.status_code}")
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        LookupError,
        TypeError,
        OverflowError,
    ) as exc:
        parser.error(f"Could not {args.command} ({type(exc).__name__})")


if __name__ == "__main__":
    main()
