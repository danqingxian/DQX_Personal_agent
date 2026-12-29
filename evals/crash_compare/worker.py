"""Drive one framework from its own environment, with a fresh process per phase."""

import argparse
import multiprocessing as mp
import os
import signal
from contextlib import ExitStack
from importlib import import_module
from multiprocessing.process import BaseProcess
from pathlib import Path
from tempfile import TemporaryDirectory

POINTS = ("tool:before", "tool:after", "model:after")


def hit(directory: Path, point: str, resume: bool, location: str) -> None:
    if not resume and point == location:
        (directory / "hit").write_text(location)
        # A worker thread can outlive kill() briefly. Never let it advance.
        os.kill(os.getpid(), signal.SIGKILL)
        while True:
            signal.pause()


def send(directory: Path, point: str, resume: bool) -> None:
    hit(directory, point, resume, "tool:before")
    with (directory / "deliveries").open("a") as sink:
        print("message-1", file=sink)
    hit(directory, point, resume, "tool:after")


def attempt(module: str, directory: Path, point: str, resume: bool, mode: str) -> None:
    run = import_module(module).run
    if mode:
        run(directory, point, resume, durability=mode)
    else:
        run(directory, point, resume)


def stop(process: BaseProcess) -> None:
    if process.is_alive():
        process.kill()
        process.join()
    process.close()


def batch(module: str, point: str, mode: str, size: int) -> list[tuple[int, bool]]:
    with ExitStack() as cleanup:
        directories = [
            Path(cleanup.enter_context(TemporaryDirectory())) for _ in range(size)
        ]
        for directory in directories:
            (directory / "deliveries").touch()
        outcomes = []
        for resume in (False, True):
            with ExitStack() as processes:
                workers = []
                for directory in directories:
                    process = mp.get_context("forkserver").Process(
                        target=attempt, args=(module, directory, point, resume, mode)
                    )
                    process.start()
                    processes.callback(stop, process)
                    workers.append(process)
                for process, directory in zip(workers, directories, strict=True):
                    process.join(30)
                    expected = 0 if resume else -signal.SIGKILL
                    if process.exitcode != expected:
                        raise RuntimeError(
                            f"{module} {point} {resume=} exit={process.exitcode}"
                        )
                    if (
                        mode
                        and (directory / f"durability-{resume}").read_text() != mode
                    ):
                        raise RuntimeError("Wrong LangGraph durability in child")
                    count = len((directory / "deliveries").read_text().splitlines())
                    if not resume and (
                        (directory / "hit").read_text() != point
                        or count != int(point != "tool:before")
                    ):
                        raise RuntimeError(
                            f"Missed crash point: {module} {point}, {count=}"
                        )
                    if resume:
                        outcomes.append((count, (directory / "unfinished").exists()))
        return outcomes


def main(adapter: str, runs: int) -> None:
    module = f"evals.crash_compare.{adapter}"
    mp.set_forkserver_preload([module])
    workers = 4 if adapter == "pydantic_dbos" else 2
    for mode in ("async", "sync") if adapter == "graph" else ("",):
        for point in POINTS:
            outcomes = []
            for start in range(0, runs, workers):
                outcomes.extend(batch(module, point, mode, min(workers, runs - start)))
            duplicates = sum(max(n - 1, 0) for n, _ in outcomes)
            lost = sum(n == 0 for n, _ in outcomes)
            unfinished = sum(failed for _, failed in outcomes)
            label = {"local": "dqx", "graph": f"LangGraph ({mode})"}.get(
                adapter, adapter
            )
            print(
                f"| {label} | {point} | {runs} | {duplicates} | {lost} | {unfinished} |",
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "adapter", choices=["graph", "openai_sdk", "pydantic_dbos", "local"]
    )
    parser.add_argument("--runs", type=int, default=100)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs must be positive")
    main(args.adapter, args.runs)
