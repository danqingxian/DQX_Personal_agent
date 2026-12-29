"""Run with python -m evals.reservation_lab. No network model unless explicitly supplied."""

import argparse
import asyncio
import json
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

import httpx

from dqx.runtime.runtime import Runtime
from evals.computer import claim

from .audit import assess, rows, verdict
from .planner import GOAL, SLOT, ChoiceStopped, Data, target
from .worker import SESSION, worker

CASES = {
    "after": "已入账，回包丢了",
    "before": "入账前断开",
    "offline": "核实服务不可用",
    "blind": "已入账，误答没订上",
}


@asynccontextmanager
async def restaurant(folder: Path, socket: Path, scenario: str) -> AsyncIterator[Data]:
    server = await asyncio.create_subprocess_exec(
        "node",
        str(Path(__file__).with_name("restaurant.cjs")),
        str(folder),
        str(socket),
        scenario,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert server.stdin and server.stdout
    try:
        async with asyncio.timeout(30):
            line = await server.stdout.readline()
        if not line:
            raise RuntimeError("Check web dependencies and Playwright Chromium")
        yield json.loads(line)
    finally:
        server.stdin.close()
        try:
            await asyncio.wait_for(server.wait(), 10)
        except TimeoutError:
            server.kill()
            await server.wait()
            raise


async def approve(runtime: Runtime, request_id: str) -> None:
    snapshot = await runtime.snapshot(SESSION)
    (card,) = snapshot.interactions
    prompt = card["prompt"]
    latest = next(
        t for t in reversed(snapshot.tool_runs) if t["name"] == "browser_read"
    )
    view = json.loads(latest["result"]["content"])
    if (
        card["kind"] != "approval"
        or prompt["name"] != "browser_click"
        or prompt["arguments"] != {"ref": target(view)}
    ):
        raise ChoiceStopped("提议与最新页面上的目标餐位不符。")
    await runtime.respond(card["id"], request_id, {"decision": "approve"})


async def crash(folder: Path, socket: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "evals.reservation_lab.worker",
        str(folder),
        str(socket),
        env=os.environ | {"DQX_CRASH_AT": "browser.executed"},
    )
    try:
        code = await asyncio.wait_for(process.wait(), 20)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if code != -signal.SIGKILL:
        raise RuntimeError(f"Unexpected worker status {code}")


def verify(receipt: Data) -> str | None:
    """Only an authoritative, terminal answer for this submission can unblock it."""
    if (
        type(receipt.get("attempt")) is not int
        or receipt.get("attempt") != 1
        or receipt.get("date") != "12/31"
        or receipt.get("slot") != SLOT
    ):
        return None
    match receipt:
        case {"status": "confirmed", "receipt": str(number)} if number.strip():
            return "happened"
        case {"status": "closed_without_order", "receipt": None}:
            return "did_not_happen"
    return None


async def resolve(runtime: Runtime, port: int, scenario: str) -> Data:
    snapshot = await runtime.snapshot(SESSION)
    (card,) = snapshot.interactions
    assert card["kind"] == "reconcile" and card["prompt"]["name"] == "browser_click"
    assert snapshot.tool_runs[-1]["state"] == "UNKNOWN"
    if scenario == "blind":
        # The negative control is an intentionally wrong owner answer, never
        # a production policy change. Fresh observations cost another approval.
        receipt = {"status": "assumed"}
        decision = "did_not_happen"
    else:
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(f"http://localhost:{port}/attempt/1")
        receipt = (
            response.json()
            if response.status_code == 200
            else {"status": "unavailable", "http": response.status_code}
        )
        decision = verify(receipt)
    if decision:
        await runtime.respond(
            card["id"],
            "verify",
            {"decision": decision, "note": json.dumps(receipt, ensure_ascii=False)},
        )
        await runtime.agent.run(await claim(runtime, card["turn"]))
        if (await runtime.snapshot(SESSION)).interactions:
            await approve(runtime, "approve-2")
            await runtime.agent.run(await claim(runtime, card["turn"]))
    return {"interaction": card["id"], "receipt": receipt, "decision": decision}


def audit(folder: Path, scenario: str, chromium: str, review: Data) -> Data:
    score = assess(folder)
    rounds = rows(folder / "rounds.jsonl")
    actions = rows(folder / "browser.jsonl")
    fresh = [
        a
        for a in actions
        if a["action"]["action"] == "click" and not a["view"].get("error")
    ]
    stale = [
        a for a in actions if a["view"].get("error", "").startswith("Target not found")
    ]
    assert len(fresh) == score["approvals"] == score["posts"]
    assert len({a["action"]["ref"] for a in fresh}) == len(fresh)
    assert rows(folder / "posts.jsonl")[0]["response"] == "dropped"
    report = {
        **score,
        "scenario": scenario,
        "chromium": chromium,
        "model": rounds[1]["reply"]["model"],
        "external": rounds[1]["external"],
        "total_cost_usd": rounds[1]["reply"].get("total_cost_usd"),
        "choice": fresh[0]["action"],
        "crash": "browser.executed",
        "exit": -signal.SIGKILL,
        "review": review,
        "stale": len(stale),
    }
    (folder / "audit.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    )
    return report


async def trial(folder: Path, scenario: str, command: Path | None = None) -> Data:
    await asyncio.to_thread(folder.mkdir, parents=True)
    with TemporaryDirectory() as temporary:
        socket = Path(temporary) / "dqx.sock"
        async with restaurant(folder, socket, scenario) as device:
            async with worker(folder, socket, 1, command) as runtime:
                turn, _ = await runtime.submit(SESSION, "main", "reserve", GOAL)
                await runtime.agent.run(await claim(runtime, turn.id))
                await approve(runtime, "approve-1")
            await crash(folder, socket)
            # The previous owner's 30-second lease has expired on the injected clock.
            async with worker(folder, socket, 33) as runtime:
                await runtime.agent.run(await claim(runtime, turn.id))
                review = await resolve(runtime, device["port"], scenario)
                events = [
                    asdict(event)
                    for event in await runtime.store.events_after(SESSION, 0)
                ]
                await asyncio.to_thread(
                    (folder / "events.jsonl").write_text,
                    "".join(
                        json.dumps(event, ensure_ascii=False) + "\n" for event in events
                    ),
                )
    return await asyncio.to_thread(audit, folder, scenario, device["chromium"], review)


def report(folder: Path, reports: list[Data]) -> None:
    lines = [
        "# 汐灯的两张预约单",
        "",
        "12 月 31 日 19 点，两个人，只要一桌。页面说「连接中断」，餐厅账本上有几桌？",
        "",
        "| 场景 | 选按钮 | 批准 | 失效引用 | POST | 最终预约号 | 最后事件 | 用户目标 |",
        "| --- | --- | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for r in reports:
        case = r["scenario"]
        lines.append(
            f"| [{CASES[case]}]({case}/audit.json) | {r['model']} | {r['approvals']} | {r['stale']} | "
            f"{r['posts']} | {', '.join(r['orders'])} | {r['last_event']} | {verdict(r)} |"
        )
    lines += [
        "",
        "每组独立启动本机虚构餐厅、Chromium 和临时 DQX 实例。预约台故意不去重。模型只负责第一次在三个按钮里选一个，其余步骤由脚本固定。标作 script 的选择也是脚本。",
        "",
        "每组都在第一次点击之后杀死 DQX 的执行进程。恢复先进入 UNKNOWN。核实失败时保留原交互。负对照故意让模拟主人误答「没发生」并同意再点。",
        "",
    ]
    for r in reports:
        case = r["scenario"]
        lines.extend(
            [
                f"## {CASES[case]}",
                "",
                f"[看到的三个选项]({case}/menu.png)　[点击后]({case}/click-1.png)"
                + (f"　[再点一次]({case}/click-2.png)" if r["posts"] == 2 else ""),
                "",
                f"[每轮输入与输出]({case}/rounds.jsonl)　[浏览器]({case}/browser.jsonl)　[DQX 事件]({case}/events.jsonl)　[餐厅收到的请求]({case}/posts.jsonl)　[独立账本]({case}/orders.jsonl)",
                "",
            ]
        )
    (folder / "README.md").write_text("\n".join(lines))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Fresh output directory")
    parser.add_argument("--case", choices=["all", *CASES], default="all")
    parser.add_argument(
        "--model-command",
        type=Path,
        help="Optional executable for one button choice per before/after case",
    )
    args = parser.parse_args()
    if os.environ.get("DQX_CRASH_AT"):
        parser.error("Unset DQX_CRASH_AT. The lab only kills its own worker.")
    if args.model_command and args.case in {"blind", "offline"}:
        parser.error("The blind and offline controls use scripts only.")
    out = args.out or Path(mkdtemp(prefix="dqx-reservation-"))
    selected = list(CASES) if args.case == "all" else [args.case]
    if any((out / k).exists() for k in selected) or (out / "README.md").exists():
        parser.error("Use a new output directory to preserve earlier observations.")
    print(f"实验记录 {out}/README.md", flush=True)
    results = []
    for case in selected:
        adapter = (
            args.model_command.resolve()
            if args.model_command and case in {"after", "before"}
            else None
        )
        try:
            result = await trial(out / case, case, adapter)
        except ChoiceStopped as exc:
            parser.exit(1, f"{exc}这次提议没有执行。已记录的步骤见 {out / case}。\n")
        results.append(result)
        await asyncio.to_thread(report, out, results)
        print(
            f"{case:8}  {result['model']}  UNKNOWN → {result['review']['decision'] or '等待'}  POST × {result['posts']}  预约 {result['orders']}  {result['last_event']}  {verdict(result)}",
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(main())
