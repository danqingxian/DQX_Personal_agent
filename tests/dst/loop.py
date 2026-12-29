"""An event loop with virtual time that hosts several simulated processes.

Every callback carries the process that scheduled it, in a context variable. That
is enough to model the two faults a single program cannot survive by itself:

* death: callbacks of a dead process never run again, so no cleanup code runs
  either. This is SIGKILL, not cancellation.
* freeze: callbacks of a frozen process are held and run late. This is SIGSTOP, a
  laptop lid, or a long garbage collection.
"""

import asyncio
import heapq
import itertools
import random
from collections.abc import Callable, Coroutine, Generator
from concurrent.futures import Executor
from contextvars import Context, ContextVar, copy_context
from typing import Any

type Job = Callable[[], object]


class Killed(BaseException):
    """Unwinds the current callback of a process that has just died."""


class Process:
    def __init__(self, name: str) -> None:
        self.name = name
        self.dead = False
        self.frozen = False
        self.held: list[asyncio.Handle] = []
        self.steps = 0
        # Runs before each callback. Faults use it to strike between two steps.
        self.before_step: Callable[[], None] | None = None
        # A single writer thread runs jobs in the order they were queued, and their
        # results come back in that order. The two do not wait for each other: the
        # first result can arrive while the second job is still queued.
        self.jobs_until = 0.0
        self.results_until = 0.0
        self.context = copy_context()
        self.context.run(PROCESS.set, self)


PROCESS: ContextVar[Process | None] = ContextVar("process", default=None)


class Task(asyncio.Task[Any]):
    """Sets of tasks iterate by hash, and the default hash is a memory address."""

    ids = itertools.count()

    def __init__(
        self,
        coro: Coroutine[Any, Any, Any],
        loop: asyncio.AbstractEventLoop,
        context: Context | None,
    ) -> None:
        self._number = next(Task.ids)
        super().__init__(coro, loop=loop, context=context)

    def __hash__(self) -> int:
        return self._number


class Loop(asyncio.BaseEventLoop):
    def __init__(
        self,
        rng: random.Random,
        run_job: Callable[[Process | None, Job], Any],
    ) -> None:
        super().__init__()
        self.clock = 0.0
        self.rng = rng
        self.run_job = run_job
        # Collecting a dead process's coroutines would run their finally blocks.
        self.graveyard: list[object] = []
        self.errors: list[dict[str, Any]] = []
        self.set_exception_handler(lambda _, context: self.errors.append(context))
        self.set_task_factory(self._make_task)
        Task.ids = itertools.count()

    def _make_task(
        self,
        loop: asyncio.AbstractEventLoop,
        coro: Coroutine[Any, Any, Any] | Generator[Any, None, Any],
        context: Context | None = None,
    ) -> asyncio.Task[Any]:
        assert isinstance(coro, Coroutine)
        task = Task(coro, loop, context)
        self.graveyard.append(task)
        return task

    def time(self) -> float:
        return self.clock

    def _run_once(self) -> None:
        # asyncio keeps these private; the real loop's select() has nothing to do.
        ready: Any = self._ready  # type: ignore[attr-defined]
        timers: Any = self._scheduled  # type: ignore[attr-defined]
        if not ready and timers:
            self.clock = max(self.clock, timers[0]._when)
        while timers and timers[0]._when <= self.clock:
            timer = heapq.heappop(timers)
            timer._scheduled = False
            ready.append(timer)
        for _ in range(len(ready)):
            handle = ready.popleft()
            if handle.cancelled():
                continue
            process = handle._context.get(PROCESS)
            if process and not self._may_run(process, handle):
                continue
            handle._run()

    def _may_run(self, process: Process, handle: asyncio.Handle) -> bool:
        if process.before_step and not process.dead and not process.frozen:
            process.before_step()
        if process.frozen:
            process.held.append(handle)
        process.steps += 1
        return not process.dead and not process.frozen

    def thaw(self, process: Process) -> None:
        process.frozen = False
        self._ready.extend(process.held)  # type: ignore[attr-defined]
        process.held.clear()

    def run_in_executor[*Ts, T](
        self, executor: Executor | None, func: Callable[[*Ts], T], *args: *Ts
    ) -> asyncio.Future[T]:
        """Run the job in one step at a random later time, then deliver its result later.

        The gap between the two is where a commit has landed but the process that
        asked for it does not know yet.
        """
        future: asyncio.Future[T] = self.create_future()
        process = PROCESS.get()

        def start() -> None:
            if future.cancelled():
                return
            try:
                result = self.run_job(process, lambda: func(*args))
            except Exception as failure:  # noqa: BLE001 - belongs to whoever queued it
                error = failure
                deliver = lambda: future.cancelled() or future.set_exception(error)
            else:
                deliver = lambda: future.cancelled() or future.set_result(result)
            at = self.clock + self.rng.expovariate(2000)
            if process:
                at = process.results_until = max(at, process.results_until + 1e-6)
            self.call_at(at, deliver)

        at = self.rng.expovariate(1000)
        if process:
            at += max(self.clock, process.jobs_until)
            process.jobs_until = at
        else:
            at += self.clock
        self.call_at(at, start)
        return future
