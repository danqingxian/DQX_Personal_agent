"""One seed as one JSON row. Separate from __main__ so a spawned process can import it."""

import logging
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import dqx

from .sim import run


def simulate(job: tuple[int, Sequence[str]]) -> dict[str, Any]:
    seed, kinds = job
    began = time.perf_counter()
    report = run(seed, kinds)
    return {
        "seed": seed,
        "imported": str(Path(dqx.__file__).resolve().parents[1]),
        "digest": report.digest,
        "faults": len(report.faults),
        "violations": [[v.kind, v.detail] for v in report.violations],
        "turns": report.turns,
        "effects": report.effects,
        "known_limit": report.known_limit,
        "virtual_seconds": round(report.seconds),
        "seconds": round(time.perf_counter() - began, 4),
        "coverage": report.coverage,
    }


def quiet() -> None:
    logging.disable(logging.CRITICAL)  # injected failures are not news
