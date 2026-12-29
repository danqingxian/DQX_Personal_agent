"""Only changed sources wake the agent. A failed read never advances the baseline."""

import asyncio
import sqlite3

from dqx.app.sources import SourceError
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore, has_open_turn

from . import collaboration, nuphos, observer
from . import records as rec
from .compose import Data
from .materials import Materials


class Follower:
    def __init__(
        self, store: SQLiteStore, runtime: Runtime, materials: Materials
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.materials = materials
        self.local: dict[str, tuple[float, tuple[str | None, ...]]] = {}
        self.limit = asyncio.Semaphore(4)

    def _due(self, db: sqlite3.Connection) -> list[tuple[Data, Data]]:
        now = self.store.clock.now()
        due = []
        uploads = dict(db.execute("SELECT ref,digest FROM uploads"))
        for row in db.execute(
            "SELECT id FROM items WHERE session=? AND json_extract(state,'$.watch')=1",
            (rec.SESSION,),
        ):
            item = rec.get(db, row[0])
            phase = rec.progress(db, item)
            if phase.get("due") is None or has_open_turn(
                db, rec.SESSION, item["thread"]
            ):
                continue
            sources = item["state"]["sources"]
            # A replaced upload bypasses the local poll interval, including
            # after a failed read. Only a successful publication advances the
            # readable baseline (e.g. an edit to a hidden sheet is immaterial).
            versions = tuple(
                uploads.get(s["ref"]) for s in sources if s["type"] == "file"
            )
            last, prior = self.local.get(item["id"], (now - 9, ()))
            fast = bool(versions) or any(s["type"] == "space" for s in sources)
            if (
                phase["due"] <= now
                or versions != prior
                or (fast and not phase["error"] and now - last >= 8)
            ):
                self.local[item["id"]] = (now, versions)
                due.append((item, phase))
        return due

    def _tick(self, db: sqlite3.Connection) -> bool:
        # Claim and advance together. Sleep or clock changes collapse any
        # backlog into one run; two pollers cannot claim the same occurrence.
        now = self.store.clock.now()
        changed = False
        rows = db.execute(
            """SELECT id FROM items WHERE session=? AND json_extract(state,'$.routine.enabled')=1
            AND json_extract(state,'$.routine.due')<=? AND json_extract(state,'$.archived')=0""",
            (rec.SESSION, now),
        ).fetchall()
        for row in rows:
            item = rec.get(db, row[0])
            if (
                has_open_turn(db, rec.SESSION, item["thread"])
                or rec.progress(db, item).get("status") in rec.BUSY
            ):
                continue
            state = item["state"]
            try:
                collaboration.set_routine(state, now, True)
            except nuphos.BundleError as error:
                collaboration.set_routine(state, now, False)
                rec.ready(db, rec.save(db, item, now), now, error=str(error))
                continue
            used = rec.automatic(db, item, now)
            if len(used) >= rec.MAX_AUTOMATIC:
                state["routine"]["due"] = max(
                    state["routine"]["due"], used[0] + rec.WINDOW + 1
                )
                rec.ready(
                    db,
                    rec.save(db, item, now),
                    now,
                    error="24 小时内已自动整理 6 次。可以手动检查。",
                    retry=used[0] + rec.WINDOW + 1,
                )
                continue
            rec.schedule(db, rec.save(db, item, now), now, "routine")
            changed = True
        return changed

    async def poll(self) -> None:
        if await self.store.transaction(self._tick):
            self.runtime.wake()
        due = await self.store.transaction(self._due, read=True)
        async with asyncio.TaskGroup() as group:
            for item, phase in due:
                group.create_task(self._check(item, phase))

    async def _check(self, item: Data, phase: Data) -> None:
        async with self.limit:
            await self._observe(item, phase)

    async def _observe(self, item: Data, phase: Data) -> None:
        key = item["id"]
        start = self.store.clock.now()
        full = phase["due"] <= start or bool(phase["error"])
        previous = item["state"]["sources"]
        observed = []
        failure = ""
        for src in previous:
            if src["type"] not in {"file", "space"} and not full:
                observed.append(src)
                continue
            try:
                observed.append(await self.materials.observe(src))
            except SourceError as exc:
                failure = src["name"][:70] + " · " + str(exc)
                break

        changed = any(
            m["digest"] != old["digest"]
            for m, old in zip(observed, previous, strict=False)
        )
        single = "rule" in item["state"]
        if not full and not changed and not failure and not single:
            return

        def commit(db: sqlite3.Connection) -> bool:
            current = rec.get(db, key)
            # A late read cannot re-enable a paused watch or overwrite a newer sample.
            if (
                current["revision"] != item["revision"]
                or rec.progress(db, current) != phase
                or has_open_turn(db, rec.SESSION, current["thread"])
            ):
                return False
            now = self.store.clock.now()
            if failure:
                rec.ready(db, current, now, error=failure)
                return False
            if single:
                observer.observe(db, current, observed[0], now, full=full)
                return False
            if not changed:
                rec.ready(db, current, now, checked=now)
                return False
            used = rec.automatic(db, current, now)
            if len(used) >= rec.MAX_AUTOMATIC:
                rec.ready(
                    db,
                    current,
                    now,
                    error="24 小时内已自动整理 6 次。可以手动检查。",
                    retry=used[0] + rec.WINDOW + 1,
                )
                return False
            record = rec.event(db, current, "page.observed", now, sources=observed)
            rec.schedule(db, current, now, "auto", record)
            return True

        if await self.store.transaction(commit):
            self.runtime.wake()
