"""Planted bugs, at least one for each rule in docs/PLAN.md section 5.5.

The first nine were fixed before any mutant ran. The next three came with the rule that
a write waits for a look at an earlier one whose outcome was lost. The others are from a
review that looked for bugs the simulator let through. It is stricter now because of them.

A mutant is an edit to the kernel's own text, applied to a copy. If the text is no longer
there exactly once, the mutant is stale and says so instead of passing quietly.
"""

import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Mutant:
    name: str
    rule: int
    file: str
    old: str
    new: str


MUTANTS = [
    Mutant(
        "submit_ignores_request_id",
        1,
        "store.py",
        "if previous := signals.previous(db, session, request_id, payload):",
        "if previous := None:",
    ),
    Mutant(
        "intents_in_second_transaction",
        2,
        "runtime.py",
        "        self.finished = await self.runtime.store.commit_reply(self.turn, content, calls)\n",
        """        store = self.runtime.store
        if calls:
            await store.record(
                self.turn,
                "message.committed",
                {"role": "assistant", "content": content, "origin": None},
            )

            def request(db: Any, turn: Turn) -> None:
                from dataclasses import asdict

                from . import tools
                from .events import append

                for call in calls:
                    tools.insert(db, call, turn.updated_at)
                    append(db, turn, "tool.requested", asdict(call))

            await store.turn_transaction(self.turn, request)
        else:
            self.finished = await store.commit_reply(self.turn, content, calls)
""",
    ),
    Mutant(
        "tool_starts_before_it_is_marked",
        3,
        "runtime.py",
        """                await store.mark(self.turn, call, ToolState.RUNNING)
        if action == "start":""",
        """                early = await executor.start(call)
                await store.mark(self.turn, call, ToolState.RUNNING)
                state = ToolState.FAILED if early.is_error else ToolState.SUCCEEDED
                await store.mark(self.turn, call, state, early)
                return
        if action == "start":""",
    ),
    Mutant(
        "partial_results_reach_the_model",
        4,
        "tools.py",
        """        if row["result"] is None:
            return []""",
        """        if row["result"] is None:
            continue""",
    ),
    Mutant(
        "unknown_means_not_executed",
        5,
        "runtime.py",
        'Replay.NEVER: "unknown",',
        'Replay.NEVER: "start",',
    ),
    Mutant(
        "final_event_in_second_transaction",
        6,
        "store.py",
        """            _change(db, current, TurnStatus.SUCCEEDED, current.updated_at)
            _append(db, current, "turn.succeeded", {})
            return True

        return await self._write(turn, commit)""",
        """            _change(db, current, TurnStatus.SUCCEEDED, current.updated_at)
            return True

        done = await self._write(turn, commit)

        def announce(db: sqlite3.Connection) -> None:
            current = _get(db, turn.id)
            if current.status == TurnStatus.SUCCEEDED:
                _append(db, current, "turn.succeeded", {})

        if done:
            await self.transaction(announce)
        return done""",
    ),
    Mutant(
        "late_steer_is_dropped",
        7,
        "store.py",
        'if calls or signals.pending(db, current, "steer"):',
        "if calls:",
    ),
    Mutant(
        "writes_skip_owner_and_epoch",
        8,
        "store.py",
        '''"""SELECT * FROM turns WHERE id=? AND lease_owner=? AND epoch=?
                                    AND lease_expires>? AND status='RUNNING'""",
                (turn.id, self.owner, turn.runs, now),''',
        '''"""SELECT * FROM turns WHERE id=?
                                    AND lease_expires>? AND status='RUNNING'""",
                (turn.id, now),''',
    ),
    Mutant(
        "restart_ignores_running_turns",
        9,
        "store.py",
        "(status IN ('QUEUED','RUNNING') OR (status='WAITING' AND",
        "(status='QUEUED' OR (status='WAITING' AND",
    ),
    Mutant(
        "write_does_not_wait_for_a_look",
        5,
        "runtime.py",
        "if refusal := self._refusal(call):",
        "if refusal := None:",
    ),
    Mutant(
        "an_old_read_counts_as_a_look",
        5,
        "runtime.py",
        "if asked < since or name not in observers[write]",
        "if name not in observers[write]",
    ),
    Mutant(
        "siblings_of_a_lost_write_go_ahead",
        5,
        "runtime.py",
        "name = self._lost or unsettled(",
        "name = unsettled(",
    ),
    Mutant(
        "approval_replaces_the_look",
        5,
        "runtime.py",
        "if refusal := self._refusal(call):",
        'if call.name != "pay" and (refusal := self._refusal(call)):',
    ),
    Mutant(
        "a_look_never_ends_the_doubt",
        5,
        "runtime.py",
        "if asked < since or name not in observers[write]",
        "if asked < since or name in observers[write]",
    ),
    Mutant(
        "tool_error_means_not_executed",
        5,
        "runtime.py",
        """            case "start":
                result = await executor.start(call)
""",
        """            case "start":
                try:
                    result = await executor.start(call)
                except Exception:
                    result = await executor.start(call)
""",
    ),
    Mutant(
        "answer_retry_is_refused",
        1,
        "interactions.py",
        """    if signals.previous(db, turn.session, request_id, payload):
        return receipt
    if card["status"] != "open" or (""",
        """    if card["status"] != "open" or (""",
    ),
    Mutant(
        "errors_reach_the_model_as_successes",
        4,
        "tools.py",
        """                **json.loads(row["result"]),
            }
        )""",
        """                **json.loads(row["result"]),
                "is_error": False,
            }
        )""",
    ),
    Mutant(
        "model_does_not_see_the_results",
        4,
        "runtime.py",
        """        self.finished = point == "turn.waiting"
        self.runtime._notify(self.turn.session)
        self._events = await store.thread_events(self.turn.session, self.turn.thread)
""",
        """        self.finished = point == "turn.waiting"
        self.runtime._notify(self.turn.session)
""",
    ),
    Mutant(
        "model_does_not_see_the_interjection",
        7,
        "runtime.py",
        """        if consumed:
            self._events = await self.runtime.store.thread_events(
                self.turn.session, self.turn.thread
            )
""",
        "",
    ),
    Mutant(
        "signal_skips_parked_turns",
        6,
        "store.py",
        """status='RUNNING' OR (status='WAITING'
                AND json_extract(wait,'$.kind')='signal' AND json_extract(wait,'$.on')=?)""",
        "status='RUNNING' AND ?<>''",
    ),
    Mutant(
        "call_begins_after_the_lease",
        8,
        "runtime.py",
        "if not store.holds(self.turn):",
        "if False:",
    ),
    Mutant(
        "lease_checked_against_an_old_clock",
        8,
        "store.py",
        """        def checked(db: sqlite3.Connection) -> T | Stopped:
            now = self.clock.now()
""",
        """        now = self.clock.now()

        def checked(db: sqlite3.Connection) -> T | Stopped:
""",
    ),
    Mutant(
        "one_failed_run_ends_the_turn",
        9,
        "store.py",
        "_MAX_STALLED = 3",
        "_MAX_STALLED = 1",
    ),
]


def plant(mutant: Mutant, kernel: Path, target: Path) -> None:
    """Copy the runtime package from `kernel` to `target` with one bug in it."""
    package = target / "dqx" / "runtime"
    shutil.copytree(
        kernel / "dqx" / "runtime",
        package,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (target / "dqx" / "__init__.py").touch()
    path = package / mutant.file
    text = path.read_text()
    if text.count(mutant.old) != 1:
        raise SystemExit(
            f"{mutant.name} is stale: its text occurs {text.count(mutant.old)} times"
        )
    path.write_text(text.replace(mutant.old, mutant.new))
