"""The example in the README keeps running, offline and without a key."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_letter_waits_survives_a_restart_and_goes_out_once() -> None:
    done = subprocess.run(
        [sys.executable, "-X", "utf8", "examples/quickstart.py"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    lines = [line.strip() for line in done.stdout.splitlines()]
    assert "这时发出去了 0 封" in lines
    assert "确认卡还在，发出去了 0 封" in lines
    assert "发出去了 1 封" in lines
    assert lines[-1].endswith("turn.succeeded")
