"""Hold the kernel to docs/PLAN.md section 5.5, using only what it committed.

The checker folds `events` into its own small model after every commit and compares
that model with the state tables. It never calls kernel code, so a kernel bug cannot
hide itself here. Rule numbers in messages refer to section 5.5.
"""

import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TERMINAL = {
    "turn.succeeded": "SUCCEEDED",
    "turn.failed": "FAILED",
    "turn.cancelled": "CANCELLED",
}
OPEN = {"QUEUED", "RUNNING", "WAITING"}


@dataclass
class Call:
    id: str
    call_id: str
    turn: str
    name: str
    order: int = 0
    run: int = 0  # the run that last started it
    state: str = "PENDING"
    card: int = 0  # the event that asked for approval
    approved: bool = False
    denied: bool = False
    result: dict[str, Any] | None = None
    confirmed: bool = False  # by the owner, not by the tool
    cleared: bool = False  # the owner said it did not happen, so it runs again
    delivered: int = 0


@dataclass
class TurnModel:
    id: str
    session: str
    thread: str
    order: int
    status: str = "QUEUED"
    run: int = 0
    owner: str | None = None
    expires: float | None = None
    wait: dict[str, Any] | None = None
    cancelled: bool = False
    # Whether each run since the last wait committed a reply or a tool result.
    progress: list[bool] = field(default_factory=list)
    steers: dict[str, str] = field(default_factory=dict)  # request id -> text
    consumed: list[str] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Lost:
    """A write whose outcome was handed to the model as unknown."""

    name: str
    event: int  # the one that said so
    asked: int  # how many calls had been asked for by then


@dataclass(frozen=True)
class Violation:
    kind: str
    detail: str
    at: float
    turn: str | None = None


class Checker:
    def __init__(
        self,
        path: Path,
        now: Callable[[], float],
        trace: Callable[[str], None],
        gated: set[str],
        harmless: set[str],
        observers: Mapping[str, frozenset[str]],
    ) -> None:
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.now = now
        self.trace = trace
        self.gated = gated
        self.harmless = harmless
        self.observers = observers
        self.lost: dict[tuple[str, str], list[Lost]] = {}  # per thread
        self.version = 0
        self.last = 0
        self.turns: dict[str, TurnModel] = {}
        self.calls: dict[str, Call] = {}
        self.cards: dict[str, dict[str, Any]] = {}
        self.requests: Counter[tuple[str, str]] = Counter()
        self.sequence: dict[str, list[int]] = {}
        self.violations: list[Violation] = []
        self.edges: Counter[str] = Counter()
        self.signalled: set[str] = set()  # conditions whose signal was acknowledged

    def report(self, kind: str, detail: str, turn: str | None = None) -> None:
        if all((v.kind, v.turn) != (kind, turn) for v in self.violations):
            self.violations.append(Violation(kind, detail, self.now(), turn))
            self.trace(f"VIOLATION {kind}: {detail}")

    def expect(self, ok: bool, kind: str, detail: str, turn: str | None = None) -> None:
        if not ok:
            self.report(kind, detail, turn)

    def unfinished(self) -> list[TurnModel]:
        return [turn for turn in self.turns.values() if turn.status in OPEN]

    def committed(self, writer: tuple[str, int, str] | None, process: str) -> None:
        """Fold what the last transaction added. `writer` is the run that made it."""
        version = self.db.execute("PRAGMA data_version").fetchone()[0]
        if version == self.version:
            return
        self.version = version
        rows = self.db.execute(
            "SELECT * FROM events WHERE id>? ORDER BY id", (self.last,)
        ).fetchall()
        batch = [(row, json.loads(row["data"])) for row in rows]
        if writer:
            self._fenced(writer, batch)
        for row, data in batch:
            self.last = row["id"]
            self.sequence.setdefault(row["session"], []).append(row["id"])
            if row["turn"] is None:
                continue
            self.trace(
                f"{process} commits {row['type']} {row['turn']} {_short(row['type'], data)}"
            )
            self._fold(row, data)
        self._intents(batch)
        self._tables()

    # Rule 8: one writer per thread, checked by lease and epoch on every write. Leases
    # are read by the checker's own clock: the time on an event is the kernel's word.
    def _fenced(
        self, writer: tuple[str, int, str], batch: list[tuple[sqlite3.Row, Any]]
    ) -> None:
        turn_id, run, owner = writer
        turn = self.turns.get(turn_id)
        if turn is None or not any(row["turn"] == turn_id for row, _ in batch):
            return
        self.expect(
            (turn.run, turn.owner) == (run, owner),
            "fence.stale_write",
            f"run {run} wrote while run {turn.run} held the turn",
            turn_id,
        )
        self.expect(
            turn.expires is not None and turn.expires > self.now(),
            "fence.expired_write",
            f"run {run} wrote after its lease expired",
            turn_id,
        )

    # Rule 2: a reply commits together with all of its tool intents.
    def _intents(self, batch: list[tuple[sqlite3.Row, Any]]) -> None:
        requested = {
            (row["turn"], data["call_id"])
            for row, data in batch
            if row["type"] == "tool.requested"
        }
        proposed = {
            (row["turn"], block["id"])
            for row, data in batch
            if row["type"] == "message.committed" and data["role"] == "assistant"
            for block in data["content"]
            if block["type"] == "tool_use"
        }
        self.expect(
            requested == proposed,
            "intent.split_from_reply",
            f"reply proposed {sorted(proposed)}, intents were {sorted(requested)}",
            next(iter(sorted(requested ^ proposed)), (None,))[0],
        )

    def _fold(self, row: sqlite3.Row, data: dict[str, Any]) -> None:
        kind, key = row["type"], row["turn"]
        if kind == "turn.queued":
            queued = any(
                (t.session, t.thread) == (row["session"], row["thread"])
                and t.status in OPEN
                for t in self.turns.values()
            )
            self.edges[f"submit to {'a busy' if queued else 'an idle'} thread"] += 1
            self.turns[key] = TurnModel(
                key, row["session"], row["thread"], len(self.turns)
            )
            self.requests[row["session"], data["request_id"]] += 1
            return
        turn = self.turns.get(key)
        if turn is None:
            self.report("event.unknown_turn", f"{kind} for a turn never queued", key)
            return
        self.expect(
            turn.status in OPEN, "turn.event_after_end", f"{kind} after the end", key
        )
        before = turn.status
        match kind:
            case "turn.started":
                self._started(turn, data)
            case "lease.renewed":
                turn.expires = data["expires"]
            case "run.interrupted":
                turn.expires = turn.owner = None
            case "turn.waiting":
                # Run.wait promises to park nothing once a signal has been raised.
                self.expect(
                    data.get("on") not in self.signalled,
                    "signal.missed",
                    f"parked until its deadline, after the signal on {data.get('on')}",
                    key,
                )
                turn.status, turn.wait = "WAITING", data
                turn.expires = turn.owner = None
                turn.progress.clear()
            case "turn.succeeded" | "turn.failed" | "turn.cancelled":
                self._ended(turn, TERMINAL[kind], data)
            case "message.committed":
                self._message(turn, data)
            case "signal.received":
                self.edges[f"{data['kind']} while {turn.status}"] += 1
                if data["kind"] == "cancel":
                    turn.cancelled = True
                else:
                    turn.steers[data["request_id"]] = data["payload"]["text"]
                    self.requests[turn.session, data["request_id"]] += 1
            case "signal.consumed":
                if data["kind"] == "steer":
                    self.expect(
                        data["request_id"] not in turn.consumed,
                        "steer.consumed_twice",
                        data["request_id"],
                        key,
                    )
                    turn.consumed.append(data["request_id"])
            case "tool.requested":
                self.calls[data["execution_id"]] = Call(
                    data["execution_id"],
                    data["call_id"],
                    key,
                    data["name"],
                    len(self.calls),
                )
            case "tool.started" | "tool.unknown" | "tool.result":
                self._tool(turn, row, data)
            case "interaction.requested":
                self.cards[data["id"]] = data | {"turn": key, "status": "open"}
                if data["kind"] in {"approval", "child"}:
                    self.calls[data["execution_id"]].state = data["state"]
                    self.calls[data["execution_id"]].card = row["id"]
            case "interaction.resolved":
                self._resolved(turn, data)
            case _:
                pass
        if turn.status != before:
            self.edges[f"{before}->{turn.status}"] += 1

    def _started(self, turn: TurnModel, data: dict[str, Any]) -> None:
        self.expect(
            data["run"] == turn.run + 1,
            "turn.run_number",
            f"run {data['run']} followed run {turn.run}",
            turn.id,
        )
        self.expect(
            turn.expires is None or turn.expires <= self.now(),
            "fence.stolen_lease",
            f"run {data['run']} started while run {turn.run} still held the lease",
            turn.id,
        )
        for other in self.turns.values():
            self.expect(
                (other.session, other.thread) != (turn.session, turn.thread)
                or other.order >= turn.order
                or other.status not in OPEN,
                "thread.out_of_order",
                f"started before {other.id} finished",
                turn.id,
            )
        if turn.status == "RUNNING":
            self.edges["RUNNING->RUNNING"] += 1
        turn.status, turn.run, turn.wait = "RUNNING", data["run"], None
        turn.owner, turn.expires = data["owner"], data["expires"]
        turn.progress.append(False)

    def _ended(self, turn: TurnModel, status: str, data: dict[str, Any]) -> None:
        outstanding = [
            c for c in self.calls.values() if c.turn == turn.id and not c.delivered
        ]
        self.expect(
            not turn.cancelled or status == "CANCELLED",
            "cancel.ignored",
            f"accepted a cancel, then ended {status}",
            turn.id,
        )
        if status == "SUCCEEDED":
            self.expect(
                not outstanding,
                "turn.ended_with_open_calls",
                f"{[c.id for c in outstanding]}",
                turn.id,
            )
            self._answered(turn)
        if status == "FAILED":
            # Three runs in a row without anything new, or a hundred runs in all.
            self.expect(
                data["error"]["code"] == "retry_limit"
                and (
                    (len(turn.progress) >= 3 and not any(turn.progress[-3:]))
                    or len(turn.progress) >= 100
                ),
                "retry_limit.too_early",
                f"{data['error']['code']}, new work per run: {turn.progress}",
                turn.id,
            )
        turn.status, turn.wait, turn.owner, turn.expires = status, None, None, None

    # Rule 7: an interjection is consumed at a commit boundary, exactly once.
    def _answered(self, turn: TurnModel) -> None:
        texts = [
            block["text"]
            for message in turn.messages
            if message["role"] == "user"
            for block in message["content"]
            if block["type"] == "text"
        ]
        for request, text in turn.steers.items():
            self.expect(
                texts.count(text) == 1,
                "steer.lost" if text not in texts else "steer.repeated",
                f"{request} appears {texts.count(text)} times",
                turn.id,
            )
        last = turn.messages[-1]
        self.expect(
            last["role"] == "assistant"
            and all(block["type"] != "tool_use" for block in last["content"]),
            "turn.ended_without_answer",
            f"last message is from {last['role']}",
            turn.id,
        )

    # Rule 4: a result is recorded first and only then shown to the model.
    def _message(self, turn: TurnModel, data: dict[str, Any]) -> None:
        turn.messages.append(data)
        if data["role"] == "assistant":
            if turn.progress:
                turn.progress[-1] = True
            return
        for block in data["content"]:
            if block["type"] != "tool_result":
                continue
            call = next(
                c
                for c in self.calls.values()
                if (c.turn, c.call_id) == (turn.id, block["tool_use_id"])
            )
            call.delivered += 1
            self.expect(
                call.result is not None
                and all(call.result[key] == block[key] for key in call.result)
                and call.delivered == 1,
                "result.shown_before_recorded",
                f"{call.id} delivered {call.delivered} times, recorded {call.result}",
                turn.id,
            )
        if any(block["type"] == "tool_result" for block in data["content"]):
            missing = [
                c.id
                for c in self.calls.values()
                if c.turn == turn.id and not c.delivered
            ]
            self.expect(
                not missing,
                "result.partial_batch",
                f"model continued without {missing}",
                turn.id,
            )

    def _in_doubt(self, turn: TurnModel) -> list[str]:
        """Writes an earlier run left without a result, not yet recorded as unknown."""
        return [
            call.id
            for call in self.calls.values()
            if call.turn == turn.id
            and call.state == "RUNNING"
            and call.run < turn.run
            and call.name in self.observers
        ]

    def _blind(self, turn: TurnModel, call: Call, lost: list[Lost]) -> None:
        """Rule 5: no write goes ahead while an earlier one may or may not have happened.

        Two kinds still do. The owner approved this call before the loss was on
        record, or the owner looked and said that this very call did not happen.
        """
        doubted = [*lost, *(key for key in self._in_doubt(turn) if key != call.id)]
        if not doubted or call.name in self.harmless:
            return
        if call.cleared:
            self.edges["ran on the owner's word during an unknown outcome"] += 1
            return
        if call.approved and all(call.card < write.event for write in lost):
            self.edges["ran on an earlier approval during an unknown outcome"] += 1
            return
        self.report(
            "observe.wrote_before_looking",
            f"{call.id} started while the outcome of {doubted} was unknown",
            turn.id,
        )

    def _tool(self, turn: TurnModel, row: sqlite3.Row, data: dict[str, Any]) -> None:
        call, kind = self.calls[data["execution_id"]], row["type"]
        lost = self.lost.setdefault((turn.session, turn.thread), [])
        if kind == "tool.started":
            self._blind(turn, call, lost)
            call.run = turn.run
            self.expect(
                not turn.cancelled,
                "cancel.started_a_tool",
                f"{call.id} started after the cancel",
                turn.id,
            )
            self.expect(
                not call.denied and (call.name not in self.gated or call.approved),
                "approval.bypassed",
                f"{call.id} started without approval",
                turn.id,
            )
            self.expect(
                call.result is None,
                "tool.restarted_after_result",
                call.id,
                turn.id,
            )
        if kind == "tool.result":
            self.expect(call.result is None, "tool.two_results", call.id, turn.id)
            call.result = data["result"]
            if turn.progress:
                turn.progress[-1] = True
            if data["state"] == "UNKNOWN":
                self.edges["unknown outcome told to the model"] += 1
                lost.append(Lost(call.name, row["id"], len(self.calls)))
            elif data["state"] == "SUCCEEDED":
                seen = [
                    write
                    for write in lost
                    if call.order >= write.asked
                    and call.name in self.observers[write.name]
                ]
                self.edges["looked after an unknown outcome"] += len(seen)
                lost[:] = [write for write in lost if write not in seen]
            elif data["state"] == "DENIED" and not call.denied:
                self.edges["write refused until a look"] += 1
                self.expect(
                    bool(lost or self._in_doubt(turn)),
                    "observe.refused_without_cause",
                    f"{call.id} was refused although no outcome was unknown",
                    turn.id,
                )
        self.edges[f"tool {call.state}->{data['state']}"] += 1
        call.state = data["state"]

    def _resolved(self, turn: TurnModel, data: dict[str, Any]) -> None:
        card = self.cards[data["id"]]
        self.expect(
            card["status"] == "open", "card.resolved_twice", data["id"], turn.id
        )
        call = self.calls[card["execution_id"]]
        decision = data.get("answer", {}).get("decision")
        card["status"] = "answered" if decision else "expired"
        card["answered_by"] = data.get("request_id")
        if decision:
            self.edges[f"respond while {turn.status}"] += 1
        if card["kind"] == "approval":
            call.approved = decision == "approve"
            call.denied = not call.approved
        call.confirmed |= decision == "happened"
        call.cleared |= decision == "did_not_happen"

    # Rule 6: state changes in the same transaction as the event that announces it.
    def _tables(self) -> None:
        for row in self.db.execute("SELECT * FROM turns"):
            turn = self.turns.get(row["id"])
            wait = json.loads(row["wait"]) if row["wait"] else None
            if turn is None:
                self.report("table.turn_without_event", row["id"], row["id"])
                continue
            told = (turn.status, turn.run, turn.owner, turn.expires, turn.wait)
            held = (
                row["status"],
                row["epoch"],
                row["lease_owner"],
                row["lease_expires"],
                wait,
            )
            self.expect(
                told == held,
                "table.turn_disagrees_with_events",
                f"events say {told}, row says {held}",
                turn.id,
            )
        rows = self.db.execute("SELECT execution_id,turn,state FROM tool_runs")
        for row in rows:
            call = self.calls.get(row["execution_id"])
            self.expect(
                call is not None and call.state == row["state"],
                "table.tool_disagrees_with_events",
                f"events say {call and call.state}, row says {row['state']}",
                row["turn"],
            )
        for row in self.db.execute("SELECT id,turn,status FROM interactions"):
            card = self.cards.get(row["id"])
            self.expect(
                card is not None and card["status"] == row["status"],
                "table.card_disagrees_with_events",
                f"events say {card and card['status']}, row says {row['status']}",
                row["turn"],
            )


def _short(kind: str, data: dict[str, Any]) -> str:
    match kind:
        case "turn.started":
            return f"run={data['run']}"
        case "message.committed":
            parts = [
                block.get("text")
                or block.get("name")
                or f"result of {block['tool_use_id']}"
                for block in data["content"]
            ]
            return f"{data['role']}: {' + '.join(parts)}"
        case "tool.requested":
            return f"{data['execution_id']} {data['name']}"
        case "tool.started" | "tool.unknown" | "tool.result":
            return f"{data['execution_id']} {data['state']}"
        case "interaction.requested":
            return f"{data['kind']} card={data['id']}"
        case "interaction.resolved":
            decision = data.get("answer", {}).get("decision")
            return f"card={data['id']} {decision or 'closed'}"
        case "signal.received" | "signal.consumed":
            return f"{data['kind']} {data['request_id']}"
        case "turn.waiting":
            return f"{data['kind']} {data.get('on') or data['interaction']}"
        case "turn.failed":
            return data["error"]["code"]
        case _:
            return ""
