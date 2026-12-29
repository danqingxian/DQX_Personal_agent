"""The round trip to the Mac (COMPUTERS.md §7, experiment 2), on loopback only.

Calls the Mac's `noop` straight through `RemoteTools` and prints the median. That skips
the gate on purpose: DQX has no rule for noop, so the gate would ask the owner every
time. The Mac is a `dqx.link.Device` that answers ok, and the relay is the server from
`dqx/link/server.py`, so the number covers Noise, framing and one relay hop on this machine.
The cross-border median needs the real relay (COMPUTERS.md 8.2).

    uv run python -m evals.computers [--calls 20]
"""

import argparse
import asyncio
import secrets
import statistics
import time
from typing import Any

from dqx.hands.remote import Mac, RemoteTools
from dqx.link.host import Host
from dqx.link.keys import b64u, device_id, generate
from dqx.link.pairing import Offer
from dqx.link.server import Relay
from dqx.runtime.types import Replay, ToolCall
from tests.fake_link import Paired
from tests.fake_mac import NOOP, FakeMac


async def answer(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """DQX's side of the Mac's calls; only its hello arrives here."""
    return {}


async def measure(calls: int) -> list[float]:
    """Seconds for each of `calls` noop calls over a fresh link."""
    relay = Relay()
    await relay.start()
    paired = Paired()
    code, _ = paired.code.open()
    dqx = generate()
    connected = asyncio.Event()

    def status(device: str, online: bool) -> None:
        if online:
            connected.set()

    host = Host(
        relay.url,
        dqx,
        b64u(secrets.token_bytes(32)),
        paired,
        answer,
        status,
        name="dqx",
    )
    offer = Offer(relay.url, device_id(dqx.public), dqx.public, code, "dqx")
    mac = FakeMac(offer, code=code)
    tasks = [asyncio.create_task(host.run()), asyncio.create_task(mac.run())]
    try:
        async with asyncio.timeout(10):
            await connected.wait()
        tools = RemoteTools(Mac(host, mac.id), [NOOP])
        times = []
        for n in range(calls):
            call = ToolCall(f"noop-{n}", "eval", f"call-{n}", "noop", {}, Replay.SAFE)
            started = time.perf_counter()
            outcome = await tools.start(call)
            times.append(time.perf_counter() - started)
            if (outcome.content, outcome.is_error) != ("ok", False):
                raise RuntimeError(f"noop answered {outcome}")
        if mac.executions != calls:
            raise RuntimeError(f"The Mac ran {mac.executions} of {calls} calls")
        return times
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await relay.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="The round trip to the Mac")
    parser.add_argument("--calls", type=int, default=20)
    calls = parser.parse_args().calls
    times = [seconds * 1000 for seconds in asyncio.run(measure(calls))]
    print(
        f"noop round trip over the loopback relay, {calls} calls: "
        f"median {statistics.median(times):.2f} ms "
        f"(min {min(times):.2f}, max {max(times):.2f})"
    )


if __name__ == "__main__":
    main()
