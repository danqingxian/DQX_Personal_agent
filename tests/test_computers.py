import asyncio
import copy
import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from dqx.app.bots import Bots
from dqx.app.commands import setup
from dqx.app.computers import SESSION, Computers, check_manifest
from dqx.app.config import Link
from dqx.app.http import create_app
from dqx.harness.agent import ChatAgent
from dqx.link.keys import b64u
from dqx.link.pairing import parse_pairing_uri
from dqx.link.server import Relay
from dqx.link.tunnel import RemoteError
from dqx.runtime.events import emit
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Agent, Event, Run
from tests.fake import FakeModel
from tests.fake_mac import FAST, NOOP, FakeMac, manifest
from tests.test_http import AUTH
from tests.test_link import running, until
from tests.test_park import ON, Parker
from tests.test_park import until as until_event
from tests.test_runtime import Clock, until_done

DQX_TOOLS = frozenset({"recall", "remember", "read_file"})


@dataclass
class DQX:
    store: SQLiteStore
    runtime: Runtime
    computers: Computers
    client: httpx.AsyncClient

    async def events(self, kind: str) -> list[Event]:
        return [e for e in await self.store.events_after(SESSION, 0) if e.type == kind]

    async def queued(self, turn: str) -> dict[str, Any]:
        return next(
            e.data
            for e in await self.store.events_after("s", 0)
            if e.turn == turn and e.type == "turn.queued"
        )


@pytest.fixture
async def relay() -> AsyncIterator[Relay]:
    relay = Relay()
    await relay.start()
    yield relay
    await relay.stop()


@asynccontextmanager
async def dqx(
    tmp_path: Path, relay: Relay | None, agent: Agent | None = None
) -> AsyncIterator[DQX]:
    """DQX with its bot directory, computers and HTTP API; the runtime is not
    claiming turns unless the test enters it."""
    async with SQLiteStore(tmp_path, Clock()) as store:
        await setup(store)
        bots = Bots(store, "iris")
        await bots.setup("script", ["recall", "remember"])
        link = Link(relay.url, relay.url, tmp_path / "link.json") if relay else None
        computers = Computers(store, link, DQX_TOOLS, retry=FAST)
        runtime = Runtime(store, agent or ChatAgent(FakeModel()))
        await computers.setup(runtime)
        app = create_app(
            runtime,
            hashlib.sha256(b"test-only").hexdigest(),
            bots=bots,
            computers=computers,
        )
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers=AUTH,
            ) as client,
            running(*([computers.run()] if link else [])),
        ):
            yield DQX(store, runtime, computers, client)


async def offer_code(b: DQX, request: str = "pair") -> FakeMac:
    """Open a code over HTTP and give it to a new Mac."""
    reply = await b.client.post("/api/computers/pairing", json={"request_id": request})
    assert reply.status_code == 200
    offer = parse_pairing_uri(reply.json()["uri"])
    return FakeMac(offer, code=offer.code)


@asynccontextmanager
async def connected(b: DQX, mac: FakeMac | None = None) -> AsyncIterator[FakeMac]:
    mac = mac or await offer_code(b)
    async with running(mac.run()):
        await until(lambda: b.computers.online(mac.id))
        yield mac


async def test_pairing_over_http_then_the_list_shows_online_and_offline(
    tmp_path: Path, relay: Relay
) -> None:
    async with asyncio.timeout(10), dqx(tmp_path, relay) as b:
        assert (await b.client.get("/api/computers")).json() == {"computers": []}
        reply = await b.client.post(
            "/api/computers/pairing", json={"request_id": "pair"}
        )
        body = reply.json()
        assert body["expires_at"] == Clock.time + 600
        offer = parse_pairing_uri(body["uri"])
        assert (offer.server, offer.name) == (relay.url, "dqx")
        mac = FakeMac(offer, code=offer.code)
        async with connected(b, mac):
            (listed,) = (await b.client.get("/api/computers")).json()["computers"]
            assert listed == {
                "id": mac.id,
                "name": "MacBook",
                "online": True,
                "paired_at": Clock.time,
                "tools": ["noop"],
                "runners": [{"id": "codex", "available": True, "hint": ""}],
            }
            version = b.computers.version(mac.id)
            assert version >= 1
        # Going offline bumps the version too, from the loop that signals it.
        await until(lambda: b.computers.version(mac.id) == version + 1)
        (listed,) = (await b.client.get("/api/computers")).json()["computers"]
        assert listed["online"] is False
        assert [e.data for e in await b.events("computer.paired")] == [
            {"id": mac.id, "key": b64u(mac.identity.public), "name": "MacBook"}
        ]
        # The code was used up: a second Mac holding it is refused.
        late = FakeMac(offer, code=offer.code)
        async with running(late.run()):
            await until(lambda: late.statuses[-1:] == ["revoked"])


async def test_pairing_needs_a_relay_and_a_request_id(tmp_path: Path) -> None:
    async with asyncio.timeout(5), dqx(tmp_path, None) as b:
        reply = await b.client.post("/api/computers/pairing", json={"request_id": "p"})
        assert reply.status_code == 503
        assert reply.json()["error"]["code"] == "link_unavailable"
        reply = await b.client.post("/api/computers/pairing", json={})
        assert reply.status_code == 400


async def test_revoke_drops_the_tunnel_and_the_key_stays_refused(
    tmp_path: Path, relay: Relay
) -> None:
    async with asyncio.timeout(15), dqx(tmp_path, relay) as b:
        async with connected(b) as mac:
            path = f"/api/computers/{mac.id}"
            body = {"request_id": "revoke"}
            first = await b.client.request("DELETE", path, json=body)
            assert first.json() == {"computer": mac.id, "revoked": True}
            assert not b.computers.online(mac.id)
            again = await b.client.request("DELETE", path, json=body)
            assert again.json() == first.json()
            await until(lambda: mac.statuses[-1:] == ["revoked"])
            assert mac.statuses == ["connecting", "online", "offline", "revoked"]
        assert (await b.client.get("/api/computers")).json() == {"computers": []}
        assert [e.data for e in await b.events("computer.revoked")] == [
            {"id": mac.id, "by": "owner"}
        ]
        for request, target, status in (
            ("other", mac.id, 404),
            ("revoke", "d-unknown", 409),
            ("unknown", "d-unknown", 404),
        ):
            reply = await b.client.request(
                "DELETE", f"/api/computers/{target}", json={"request_id": request}
            )
            assert reply.status_code == status
        # A fresh code does not bring the old key back, and stays open for a new Mac.
        code = parse_pairing_uri(b.computers.pair()["uri"]).code
        back = mac.again(code)
        async with running(back.run()):
            await until(lambda: back.statuses[-1:] == ["revoked"])
        assert back.statuses == ["connecting", "revoked"]
        async with connected(b, FakeMac(mac.offer, code=code)) as other:
            assert other.id != mac.id


async def test_the_computer_revokes_itself_and_hears_the_answer(
    tmp_path: Path, relay: Relay
) -> None:
    async with asyncio.timeout(10), dqx(tmp_path, relay) as b:
        async with connected(b) as mac:
            assert await mac.revoke() == {}
            await until(lambda: mac.statuses[-1:] == ["revoked"])
        assert [e.data for e in await b.events("computer.revoked")] == [
            {"id": mac.id, "by": "computer"}
        ]
        assert (await b.client.get("/api/computers")).json() == {"computers": []}


async def test_the_manifest_is_recorded_only_when_it_changes(
    tmp_path: Path, relay: Relay
) -> None:
    async with asyncio.timeout(10), dqx(tmp_path, relay) as b, connected(b) as mac:
        before = b.computers.version(mac.id)
        hello = {"manifest": mac.manifest}
        assert await mac.device.call("computer.hello", hello, 5) == {}
        assert len(await b.events("computer.manifest")) == 1
        changed = manifest(NOOP, NOOP | {"name": "noop_two"})
        await mac.device.call("computer.hello", {"manifest": changed}, 5)
        recorded = await b.events("computer.manifest")
        assert [e.data["manifest"] for e in recorded] == [mac.manifest, changed]
        assert b.computers.version(mac.id) == before + 2
        with pytest.raises(RemoteError) as refused:
            await mac.device.call("work.start", {}, 5)
        assert refused.value.code == "UNKNOWN_METHOD"


def bad(change: str) -> object:
    """A copy of the fake Mac's manifest broken in one way."""
    good: dict[str, Any] = copy.deepcopy(manifest(NOOP))
    tool = good["tools"][0]
    match change:
        case "not an object":
            return ["noop"]
        case "extra key":
            good["extra"] = 1
        case "version":
            good["v"] = True
        case "name":
            good["name"] = ""
        case "tool name":
            tool["name"] = "Noop!"
        case "collides with DQX":
            tool["name"] = "remember"
        case "duplicate tool":
            good["tools"].append(tool)
        case "schema":
            tool["input_schema"] = {}
        case "replay":
            tool["replay"] = "twice"
        case "action":
            tool["rule"]["clean"] = "maybe"
        case "missing column":
            del tool["rule"]["reads_external"]
        case "bool column":
            tool["rule"]["outward"] = 0
        case "runner":
            good["runners"][0]["available"] = "yes"
        case "too large":
            tool["input_schema"]["description"] = "x" * 64 * 1024
        case _:
            raise AssertionError(change)
    return good


@pytest.mark.parametrize(
    "change",
    [
        "not an object",
        "extra key",
        "version",
        "name",
        "tool name",
        "collides with DQX",
        "duplicate tool",
        "schema",
        "replay",
        "action",
        "missing column",
        "bool column",
        "runner",
        "too large",
    ],
)
def test_a_bad_manifest_is_refused(change: str) -> None:
    with pytest.raises(RemoteError) as refused:
        check_manifest(bad(change), DQX_TOOLS)
    assert refused.value.code == "INVALID_MANIFEST"


def test_a_good_manifest_passes() -> None:
    good = manifest(NOOP)
    assert check_manifest(good, DQX_TOOLS) is good


async def test_a_mac_whose_manifest_collides_stays_offline(
    tmp_path: Path, relay: Relay
) -> None:
    async with asyncio.timeout(10), dqx(tmp_path, relay) as b:
        mac = await offer_code(b)
        mac.manifest = manifest(NOOP | {"name": "recall"})
        async with running(mac.run()):
            await until(lambda: mac.refused is not None)
            assert mac.refused is not None
            assert mac.refused.code == "INVALID_MANIFEST"
            assert "recall is one of DQX's own tools" in str(mac.refused)
            assert not b.computers.online(mac.id)
        assert await b.events("computer.manifest") == []


async def paired(store: SQLiteStore, device: str, *tools: dict[str, Any]) -> None:
    """A computer paired earlier, with its manifest when tools are given."""

    def write(db: sqlite3.Connection) -> None:
        data = {"id": device, "key": "", "name": "MacBook"}
        emit(db, SESSION, device, "computer.paired", data, 1.0)
        if tools:
            data = {"id": device, "manifest": manifest(*tools)}
            emit(db, SESSION, device, "computer.manifest", data, 1.0)

    await store.transaction(write)


async def test_turn_queued_carries_the_bound_computers_tools(tmp_path: Path) -> None:
    async with asyncio.timeout(5), dqx(tmp_path, None) as b:
        await paired(b.store, "d-mac", NOOP)
        await paired(b.store, "d-new")

        async def bind(request: str, change: dict[str, Any]) -> httpx.Response:
            body = {"request_id": request, "bot": change}
            return await b.client.patch("/api/bots/iris", json=body)

        async def snapshot(request: str) -> object:
            turn, _ = await b.runtime.submit("s", request, request, "hi")
            return (await b.queued(turn.id)).get("computer")

        assert await snapshot("unbound") is None
        assert (await bind("bind", {"computer": "d-mac"})).status_code == 200
        assert await snapshot("bound") == {"id": "d-mac", "tools": [NOOP]}
        await bind("codex", {"harness": "codex"})
        assert await snapshot("codex") == {"id": "d-mac", "tools": []}
        await bind("new", {"harness": "dqx", "computer": "d-new"})
        assert await snapshot("no manifest") == {"id": "d-new", "tools": []}
        await bind("back", {"computer": "d-mac"})
        await b.client.request(
            "DELETE", "/api/computers/d-mac", json={"request_id": "revoke"}
        )
        assert await snapshot("revoked") == {"id": "d-mac", "tools": []}


async def test_a_bot_binds_only_to_a_paired_computer(tmp_path: Path) -> None:
    async with asyncio.timeout(5), dqx(tmp_path, None) as b:
        await paired(b.store, "d-mac", NOOP)

        async def change(request: str, patch: dict[str, Any]) -> int:
            body = {"request_id": request, "bot": patch}
            return (await b.client.patch("/api/bots/iris", json=body)).status_code

        assert await change("unknown", {"computer": "d-none"}) == 400
        assert await change("codex alone", {"harness": "codex"}) == 400
        assert await change("harness", {"harness": "claude"}) == 400
        assert await change("bind", {"harness": "codex", "computer": "d-mac"}) == 200
        await b.client.request(
            "DELETE", "/api/computers/d-mac", json={"request_id": "revoke"}
        )
        # Bound before the revocation: other edits still work, a new binding does not.
        assert await change("persona", {"persona": "still iris"}) == 200
        assert await change("rebind", {"computer": None, "harness": "dqx"}) == 200
        assert await change("revoked", {"computer": "d-mac"}) == 400
        created = {
            "name": "rose",
            "persona": "p",
            "model": "script",
            "tools": [],
            "memory": "rose",
            "hosts": [],
            "computer": "d-mac",
        }
        reply = await b.client.post(
            "/api/bots", json={"request_id": "rose", "bot": created}
        )
        assert reply.status_code == 400


@dataclass
class WaitForMac:
    """Parks until the Mac says hello, as the Codex adapter will."""

    device: str
    runs: int = 0

    async def run(self, run: Run) -> None:
        self.runs += 1
        if self.runs == 1 and await run.wait(f"computer:{self.device}", 10_000):
            return
        while not run.finished:
            await run.inbox()
            await run.reply([{"type": "text", "text": "the Mac is back"}])


async def test_a_turn_waiting_on_the_mac_wakes_when_it_says_hello(
    tmp_path: Path, relay: Relay
) -> None:
    async with asyncio.timeout(10), dqx(tmp_path, relay) as b:
        mac = await offer_code(b)
        agent = WaitForMac(mac.id)
        b.runtime.agent = agent
        async with b.runtime:
            await b.runtime.submit("s", "main", "ask", "hello")
            waiting = await until_event(b.runtime, "turn.waiting")
            assert waiting.data["on"] == f"computer:{mac.id}"
            async with connected(b, mac):
                events = await until_done(b.runtime, waiting.id)
        assert agent.runs == 2
        assert events[-1].type == "turn.succeeded"


async def test_ag_ui_keeps_the_segment_open_through_a_signal_wait(
    tmp_path: Path,
) -> None:
    agent = Parker()
    async with asyncio.timeout(10), dqx(tmp_path, None, agent) as b, b.runtime:
        start = {
            "threadId": "s",
            "runId": "one",
            "messages": [{"role": "user", "content": "go"}],
        }
        answer = asyncio.create_task(b.client.post("/api/ag-ui", json=start))
        await until_event(b.runtime, "turn.waiting")
        agent.ready = True
        await b.runtime.signal(ON)
        reply = await answer
    frames = [
        json.loads(line[6:])
        for line in reply.text.splitlines()
        if line.startswith("data: ")
    ]
    assert [f["delta"] for f in frames if f["type"] == "TEXT_MESSAGE_CONTENT"] == [
        "answered"
    ]
    assert frames[-1]["type"] == "RUN_FINISHED"
    assert frames[-1]["outcome"] == {"type": "success"}
