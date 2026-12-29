"""Which WebArena-Infinity tasks are used, and how one app is served and checked.

The downloaded benchmark stays outside this repository. Only task numbers are
kept here, so the list can be frozen before anyone has seen a result on it.
"""

import importlib.util
import json
import random
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import requests

BENCH = Path.home() / "code/dqx-bench/web"
CHROMIUM = (
    Path.home() / "Library/Caches/ms-playwright/chromium_headless_shell-1255"
    "/chrome-headless-shell-mac-arm64/chrome-headless-shell"
)
# The paypal app is left out: its tasks buy currency.
APPS = [
    "gmail",
    "gmail-accounts-and-contacts",
    "superhuman-general",
    "xero-invoicing",
    "gitlab-plan-and-track",
]
LEVELS = ["easy", "medium", "hard"]
SEED = 20261222
FROZEN = Path(__file__).with_name("tasks.json")
CHECKED = Path(__file__).with_name("excluded.json")

type Data = dict[str, Any]


def folder(app: str) -> Path:
    return BENCH / "infinity/apps" / app


def load(app: str) -> list[Data]:
    return json.loads((folder(app) / "real-tasks.json").read_text())


def verify(app: str, task: Data, url: str) -> tuple[bool, str]:
    """The benchmark's own verdict. As in its runner, a verifier that raises says no."""
    path = folder(app) / task["verify"]
    spec = importlib.util.spec_from_file_location("verifier", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        passed, message = module.verify(url)
    except Exception as error:  # noqa: BLE001 - whatever the benchmark's code raises
        return False, f"Verifier exception: {type(error).__name__}: {error}"
    return bool(passed), str(message)


@contextmanager
def serve(app: str) -> Iterator[str]:
    """A new server on a free port, because the benchmark's starter kills whoever holds the port."""
    with socket.socket() as probe:
        probe.bind(("localhost", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "server.py", "--port", str(port)],
        cwd=folder(app),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://localhost:{port}"
    try:
        for _ in range(100):
            try:
                requests.get(url, timeout=1)
                break
            except requests.ConnectionError:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"{app} did not start")
        yield url
    finally:
        server.terminate()
        server.wait()


def seed(url: str) -> None:
    """Opens the app once, which makes it hand its seed state to the server."""
    with TemporaryDirectory() as profile:
        browser = subprocess.Popen(
            [
                str(CHROMIUM),
                f"--user-data-dir={profile}",
                "--remote-debugging-port=0",
                url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(150):
                if requests.get(url + "/api/state", timeout=5).ok:
                    return
                time.sleep(0.1)
            raise RuntimeError(f"{url} never sent its state")
        finally:
            browser.terminate()
            browser.wait()


def check() -> None:
    """Writes the excluded tasks. The rule was fixed before any agent ran.

    A task is out only if its verifier passes or raises on the untouched app,
    or if the benchmark's own sanity check cannot construct a state it accepts
    (`sanity/*.txt`, where all 560 passed).
    """
    excluded: list[Data] = []
    total = 0
    for app in APPS:
        with serve(app) as url:
            seed(url)
            for task in load(app):
                total += 1
                passed, message = verify(app, task, url)
                if passed or message.startswith("Verifier exception"):
                    reason = "raises" if not passed else "passes"
                    excluded.append(
                        {
                            "app": app,
                            "id": task["id"],
                            "reason": f"Verifier {reason} on the untouched app",
                        }
                    )
    CHECKED.write_text(json.dumps(excluded, indent=1) + "\n")
    print(f"{total} tasks checked, {len(excluded)} excluded")


def pick() -> None:
    """Freezes 12 tasks to develop on and 100 others to measure on.

    The first 60 measured tasks have four from every app and level. The next 40
    lean on hard tasks, which the benchmark has most of.
    """
    if FROZEN.exists():
        raise SystemExit("The list is frozen")
    rng = random.Random(SEED)
    out = {(row["app"], row["id"]) for row in json.loads(CHECKED.read_text())}
    pools: dict[tuple[str, str], list[Data]] = {}
    for app in APPS:
        for level in LEVELS:
            rows = [
                {"app": app, "id": task["id"], "difficulty": level}
                for task in load(app)
                if task["difficulty"] == level and (app, task["id"]) not in out
            ]
            rng.shuffle(rows)
            pools[app, level] = rows

    def take(plan: dict[str, int]) -> list[Data]:
        chosen = [
            pools[app, level].pop()
            for app in APPS
            for level, count in plan.items()
            for _ in range(count)
        ]
        # A run that stops early still covers every app and level.
        rng.shuffle(chosen)
        return chosen

    cells = [(app, level) for app in APPS for level in LEVELS]
    dev = [pools[cell].pop() for cell in rng.sample(cells, 12)]
    main = take({"easy": 4, "medium": 4, "hard": 4})
    main += take({"easy": 2, "medium": 2, "hard": 4})
    commit = subprocess.run(
        ["git", "-C", str(BENCH / "infinity"), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    frozen = {"seed": SEED, "infinity": commit, "dev": dev, "main": main}
    lines = json.dumps(frozen).replace('{"app"', '\n  {"app"').replace("}], ", "}],\n ")
    FROZEN.write_text(lines + "\n")
    print(f"{len(dev)} dev and {len(main)} main tasks")
