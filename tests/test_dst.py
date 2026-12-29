"""The simulator itself: it replays exactly, passes on this kernel, and has teeth."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.dst.mutants import MUTANTS, Mutant, plant
from tests.dst.sim import run

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("seed", range(20))
def test_a_schedule_breaks_nothing(seed: int) -> None:
    report = run(seed)
    assert not report.kinds, report.violations
    assert sum(report.turns.values()) > 0


def test_seeds_replay_exactly_in_another_process(tmp_path: Path) -> None:
    out = tmp_path / "runs.jsonl"
    command = [sys.executable, "-m", "tests.dst", "run", "--seeds", "180:220"]
    subprocess.run(
        [*command, "--jobs", "1", "--out", str(out)],
        cwd=ROOT,
        env=os.environ | {"PYTHONHASHSEED": "1"},
        capture_output=True,
        check=True,
    )
    digests = {
        row["seed"]: row["digest"]
        for row in map(json.loads, out.read_text().splitlines())
    }
    assert digests == {seed: run(seed).digest for seed in range(180, 220)}


@pytest.mark.parametrize("mutant", MUTANTS, ids=lambda mutant: mutant.name)
def test_a_planted_bug_still_fits_the_kernel(tmp_path: Path, mutant: Mutant) -> None:
    plant(mutant, ROOT, tmp_path)


def test_another_checkout_can_be_the_kernel(tmp_path: Path) -> None:
    """A checkout has a tests package of its own, which must not hide the simulator."""
    checkout = tmp_path / "checkout"
    (checkout / "tests").mkdir(parents=True)
    (checkout / "tests" / "__init__.py").touch()
    plant(MUTANTS[1], ROOT, checkout)
    out = tmp_path / "runs.jsonl"
    command = [sys.executable, "-m", "tests.dst", "run", "--kernel", str(checkout)]
    subprocess.run(
        [*command, "--seeds", "0:1", "--out", str(out)], cwd=ROOT, check=True
    )
    row = json.loads(out.read_text())
    assert row["imported"] == str(checkout.resolve())
    assert "intent.split_from_reply" in {kind for kind, *_ in row["violations"]}
