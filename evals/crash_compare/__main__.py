"""Run the comparison without installing framework dependencies into DQX."""

import argparse
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

PACKAGES = {
    "graph": (
        "langgraph==1.2.20",
        "langgraph-checkpoint-sqlite==3.1.3",
        "langchain-core==1.8.0",
    ),
    "openai_sdk": ("openai-agents==0.24.0",),
    "pydantic_dbos": ("pydantic-ai-slim[dbos]==2.68.0", "dbos==3.4.0"),
    "local": (),
}


def compare(adapter: str, runs: int) -> str:
    command = [sys.executable]
    if packages := PACKAGES[adapter]:
        command = [
            "uv",
            "run",
            "--isolated",
            "--no-project",
            "--python",
            "3.12",
            "--default-index",
            "https://pypi.org/simple",
        ]
        for package in packages:
            command.extend(["--with", package])
        command.append("python")
    command.extend(["-m", "evals.crash_compare.worker", adapter, "--runs", str(runs)])
    env = {
        k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG") if k in os.environ
    }
    env["OTEL_SDK_DISABLED"] = "true"
    completed = subprocess.run(
        command, env=env, text=True, stdout=subprocess.PIPE, check=True
    )
    return "\n".join(
        line for line in completed.stdout.splitlines() if line.startswith("| ")
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", choices=PACKAGES)
    parser.add_argument("--runs", type=int, default=100)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs must be positive")
    adapters = [args.adapter] if args.adapter else list(PACKAGES)
    with ThreadPoolExecutor(max_workers=len(adapters)) as pool:
        jobs = [pool.submit(compare, name, args.runs) for name in adapters]
        print(
            "| framework | crash point | runs | duplicate sends | lost sends | unfinished |"
        )
        print("|---|---|---:|---:|---:|---:|")
        for job in jobs:
            print(job.result(), flush=True)


if __name__ == "__main__":
    main()
