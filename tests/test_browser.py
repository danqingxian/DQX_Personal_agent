import asyncio
import json
import socket
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest

from computer.broker import BotBrowser
from computer.protocol import Data
from dqx.app.bots import Bots
from dqx.app.takeover import BrowserTools
from dqx.hands.browser import Browser
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.harness.policy import Policy
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Approval,
    Replay,
    Stopped,
    ToolCall,
    ToolOutcome,
    ToolState,
)
from tests.fake import FakeModel
from tests.test_http import Clock
from tests.test_items import claim


async def test_proxy_pins_public_resources_and_blocks_private_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    computer = BotBrowser("iris")
    dns = AsyncMock(return_value=[(socket.AF_INET6, 0, 0, "", ("2000::1", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    upstream = Mock(spec=asyncio.StreamWriter)
    response = asyncio.StreamReader()
    response.feed_eof()
    connect = AsyncMock(return_value=(response, upstream))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    # SOCKS5 connect to a CDN outside the bot's navigation grants.
    request = asyncio.StreamReader()
    request.feed_data(b"\x05\x01\x00\x05\x01\x00\x03\x08cdn.test\x01\xbbdata")
    request.feed_eof()
    await computer.tunnel(request, Mock(spec=asyncio.StreamWriter))
    connect.assert_awaited_once_with("2000::1", 443, family=socket.AF_INET6)
    upstream.write.assert_called_once_with(b"data")
    with pytest.raises(PermissionError):
        await computer.connect("cdn.test", 8080)
    for address in ("::1", "fd00::1", "ff0e::1"):
        dns.return_value = [(socket.AF_INET6, 0, 0, "", (address, 443))]
        with pytest.raises(PermissionError):
            await computer.connect("private.test", 443)
    assert connect.await_count == 1


async def test_open_grants_follow_container_across_runs_and_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    computer = BotBrowser("iris")
    monkeypatch.setattr("computer.containers.ROOT", tmp_path)
    monkeypatch.setattr("computer.containers.docker", AsyncMock(return_value=""))
    monkeypatch.setattr(computer, "launch", AsyncMock())
    reader = AsyncMock(spec=asyncio.StreamReader)
    reader.readline.return_value = b'{"text":"JD"}\n'
    writer = Mock(spec=asyncio.StreamWriter)
    monkeypatch.setattr(
        asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
    )

    async def control(bot: str, hosts: list[str], action: Data, path: Path) -> Data:
        return await computer.execute(hosts, action)

    monkeypatch.setattr("dqx.hands.browser.control", control)
    for host in ("jobs.test", "careers.test"):
        browser = Browser("iris", ["configured.test"])
        call = ToolCall(
            "e", "t", "c", "browser_open", {"url": f"https://{host}/"}, Replay.NEVER
        )
        assert not (await browser.start(call)).is_error
    read = ToolCall("e", "t", "c", "browser_read", {}, Replay.SAFE)
    assert not (await Browser("iris", ["configured.test"]).start(read)).is_error
    await computer.execute([], {"action": "screenshot", "owner": True})
    await computer.stop()
    await computer.execute(["configured.test"], {"action": "read"})
    grants = [set(json.loads(c.args[0])["hosts"]) for c in writer.write.call_args_list]
    assert grants[0] == {"configured.test", "jobs.test"}
    assert grants[1] == grants[2] == {"configured.test", "jobs.test", "careers.test"}
    assert grants[3] == {"jobs.test", "careers.test"}
    assert grants[4] == {"configured.test"}


@pytest.mark.parametrize(
    "removal",
    [
        "old",
        RuntimeError("No such container: old"),
        RuntimeError("removal of container old is already in progress"),
    ],
)
async def test_stopped_container_must_release_its_name_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removal: str | RuntimeError
) -> None:
    monkeypatch.setattr("computer.containers.ROOT", tmp_path)
    docker = AsyncMock(side_effect=["old", "", removal, "old", ""])
    monkeypatch.setattr("computer.containers.docker", docker)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    await BotBrowser("iris").stop_container()

    filters = (
        "--filter",
        "label=dqx-next-computer=true",
        "--filter",
        "name=^/dqx-next-computer-iris$",
    )
    lookup = call("ps", "-aq", *filters)
    assert docker.await_args_list == [
        lookup,
        call("ps", "-q", *filters),
        call("rm", "-f", "old"),
        lookup,
        lookup,
    ]
    sleep.assert_awaited_once_with(0.1)


async def test_three_consecutive_action_failures_retire_only_that_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    computer = BotBrowser("iris")
    monkeypatch.setattr("computer.containers.ROOT", tmp_path)
    docker = AsyncMock(side_effect=["container-id", "container-id", "", "", ""])
    monkeypatch.setattr("computer.containers.docker", docker)

    async def launch() -> None:
        computer.proxy = Mock(spec=asyncio.Server)

    start = AsyncMock(side_effect=launch)
    monkeypatch.setattr(computer, "launch", start)
    reader = AsyncMock(spec=asyncio.StreamReader)
    writer = Mock(spec=asyncio.StreamWriter)
    monkeypatch.setattr(
        asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
    )
    failure = {"error": "Browser action failed.", "actionFailed": True}

    async def reply(result: Data) -> None:
        reader.readline.return_value = json.dumps(result).encode() + b"\n"
        assert await computer.execute([], {"action": "read"}) == result

    reader.readline.return_value = b'{"text":"JD"}\n'
    await computer.execute([], {"action": "open", "url": "https://jobs.test/"})
    for interruption in ({"text": "JD"}, {"error": "Owner handoff required"}):
        await reply(failure)
        await reply(failure)
        await reply(interruption)
    await reply({"error": "Click timed out.", "actionFailed": True})
    await reply({"error": "Target not found.", "actionFailed": True})
    docker.assert_not_awaited()
    assert computer.approved == {"jobs.test"}
    await reply({"error": "Page crashed and was reset.", "actionFailed": True})
    docker.assert_has_awaits(
        [call("stop", "-t", "6", "container-id"), call("rm", "-f", "container-id")]
    )
    assert computer.proxy is None and not computer.approved
    start.assert_awaited_once()
    await reply(failure)
    assert start.await_count == 2 and computer.proxy is not None
    assert json.loads(writer.write.call_args.args[0])["hosts"] == []


def test_browser_read_explains_how_to_open_links() -> None:
    descriptions = {
        d["name"]: d["description"] for d in Browser("iris", []).definitions
    }
    assert "address" in descriptions["browser_read"]
    assert "browser_open" in descriptions["browser_read"]


@pytest.mark.parametrize("vision", [False, True])
async def test_model_only_sees_screenshot_with_vision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vision: bool
) -> None:
    model = FakeModel("ok")
    stream = Mock(wraps=model.stream)
    monkeypatch.setattr(model, "stream", stream)
    async with SQLiteStore(tmp_path, Clock()) as store:
        tools = Registry(BrowserTools(store, "iris", [], vision=vision))
        agent = ChatAgent(model, tools.definitions)
        runtime = Runtime(store, agent, tools, Policy())
        turn, _ = await runtime.submit("s", "main", "m", "inspect")
        await agent.run(await claim(runtime, turn.id))
    offered = {tool["name"] for tool in stream.call_args.args[2]}
    assert "browser_read" in offered
    assert ("browser_screenshot" in offered) == vision


async def test_browser_gate_and_no_owner_flag_in_tool(tmp_path: Path) -> None:
    browser = Browser("iris", [])
    assert browser.replay("browser_read") == Replay.SAFE
    assert browser.replay("browser_click") == Replay.NEVER
    async with SQLiteStore(tmp_path, Clock()) as store:
        bots = Bots(store, "iris")
        await bots.setup("script", ["browser_open", "browser_click"])
        await bots.change("PATCH", "edit", "iris", {"hosts": ["example.org"]})
        turn, _ = await store.accept_turn("s", "main", "m", "open")
        history = await store.thread_events("s", "main")
        for host, decision in [
            ("example.org", "allow"),
            ("example.org.evil", Approval("always")),
        ]:
            call = ToolCall(
                "a",
                turn.id,
                "x",
                "browser_open",
                {"url": "https://" + host},
                Replay.NEVER,
            )
            assert Policy().decide(call, turn, history) == decision
        click = ToolCall(
            "a",
            turn.id,
            "x",
            "browser_click",
            {"ref": "id", "owner": True},
            Replay.NEVER,
        )
        assert Policy().decide(click, turn, history) == Approval(
            "always", target="没有读到的控件"
        )
        assert (await browser.start(click)).is_error


async def test_owner_only_handoff_resumes_with_new_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dqx.app import takeover
    from dqx.runtime.types import InteractionAlreadyAnswered

    sent = []

    async def control(
        bot: str, hosts: list[str], action: dict[str, object], path: Path
    ) -> dict[str, str]:
        sent.append(action["action"])
        return {"text": "logged in"}

    monkeypatch.setattr("dqx.hands.browser.control", control)
    monkeypatch.setattr(takeover, "control", control)
    async with SQLiteStore(tmp_path, Clock()) as store:
        await Bots(store, "iris").setup("script", ["hand_over", "mail_search"])
        runtime = Runtime(
            store,
            ChatAgent(FakeModel()),
            takeover.BrowserTools(store, "iris", []),
            Policy(),
        )
        queued, _ = await runtime.submit("s", "main", "m", "login")
        run = await claim(runtime, queued.id)
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "id": "a",
                    "name": "hand_over",
                    "input": {"reason": "login"},
                }
            ]
        )
        await run.settle()
        (card,) = (await store.snapshot("s")).interactions
        assert card["kind"] == "handoff"
        assert "policy" not in card["prompt"]
    async with SQLiteStore(tmp_path, Clock()) as store:
        await Bots(store, "iris").setup("script", ["hand_over", "mail_search"])
        runtime = Runtime(
            store,
            ChatAgent(FakeModel()),
            takeover.BrowserTools(store, "iris", []),
            Policy(),
        )
        for _ in range(2):
            await takeover.live(
                store,
                card["id"],
                {"action": "type", "text": "never-record-this", "request_id": "type"},
                "test-only",
            )
        await runtime.respond(card["id"], "done", {"decision": "done"})
        with pytest.raises(InteractionAlreadyAnswered):
            await takeover.live(store, card["id"], None, "test-only")
        run = await claim(runtime, queued.id)
        await run.settle()
        assert "logged in" in str(run.history())
        # The plan from before the handover must not survive it.
        assert "Plans made before the handover are void" in str(run.history())
        assert sent == ["type", "read"]
        assert "never-record-this" not in str(await store.events_after("s", 0))

        # This page arrived as a hand_over result, without a browser_open in the thread.
        def check_mail(current: Run) -> None:
            search = ToolCall(
                "search",
                current.turn.id,
                "mail",
                "mail_search",
                {"query": "B-118"},
                Replay.SAFE,
            )
            assert Policy().decide(search, current.turn, current.history()) == Approval(
                "always"
            )

        check_mail(run)
        await run.reply([{"type": "text", "text": "done"}])
        later, _ = await runtime.submit("s", "main", "more", "Look up the application")
        check_mail(await claim(runtime, later.id))


async def _request_handoff(runtime: Runtime) -> Run:
    queued, _ = await runtime.submit("s", "main", "login", "login")
    run = await claim(runtime, queued.id)
    await run.reply(
        [
            {
                "type": "tool_use",
                "id": "h",
                "name": "hand_over",
                "input": {"reason": "login"},
            }
        ]
    )
    return run


@pytest.mark.parametrize("interruption", ["none", "disconnect", "worker", "owner"])
async def test_handoff_waits_for_a_read_from_another_run_on_the_same_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    entered, release, prepared = (asyncio.Event() for _ in range(3))
    received = []

    async def control(bot: str, hosts: list[str], action: Data, path: Path) -> Data:
        if bot == "iris":
            entered.set()
            await release.wait()
        received.append(bot)
        if bot == "iris" and interruption == "disconnect":
            raise OSError("browser disconnected")
        return {"text": "before login"}

    class Handoff(BrowserTools):
        async def start(self, call: ToolCall) -> ToolOutcome:
            result = await super().start(call)
            prepared.set()
            return result

    monkeypatch.setattr("dqx.hands.browser.control", control)
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        await Bots(store, "iris").setup("script", ["hand_over", "browser_read"])
        runtime = Runtime(store, ChatAgent(FakeModel()), Handoff(store, "iris", []))
        run = await _request_handoff(runtime)
        call = ToolCall("e", "other", "r", "browser_read", {}, Replay.SAFE)
        other = BrowserTools(store, "iris", [])
        inflight = asyncio.create_task(other.start(call))
        await entered.wait()
        handoff = asyncio.create_task(run.settle())
        await prepared.wait()
        # Everything up to the attempt to commit the card has run. Neither
        # this database nor an unrelated browser should be blocked.
        cards = (await store.snapshot("s")).interactions
        await BrowserTools(store, "rose", []).start(call)
        if interruption == "worker":
            handoff.cancel()
            with pytest.raises(asyncio.CancelledError):
                await handoff
            assert not (await store.snapshot("s")).interactions
            handoff = asyncio.create_task(run.settle())
        if interruption == "owner":
            await runtime.cancel(run.turn.id, "stop")
        release.set()
        assert (await inflight).is_error == (interruption == "disconnect")
        assert not cards
        if interruption == "owner":
            with pytest.raises(Stopped):
                await handoff
            assert not (await store.snapshot("s")).interactions
            assert not (await other.start(call)).is_error
            return
        await handoff
        (card,) = (await store.snapshot("s")).interactions
        assert card["kind"] == "handoff"
        assert (await other.start(call)).is_error
        assert received == ["rose", "iris"]


async def test_returning_control_waits_for_the_owners_last_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dqx.app import takeover

    entered, release, reading = (asyncio.Event() for _ in range(3))
    received = []

    async def control(bot: str, hosts: list[str], action: Data, path: Path) -> Data:
        if action.get("owner"):
            entered.set()
            await release.wait()
        received.append(action["action"])
        return {"text": "updated page"}

    monkeypatch.setattr("dqx.hands.browser.control", control)
    monkeypatch.setattr(takeover, "control", control)
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        await Bots(store, "iris").setup("script", ["hand_over"])
        desktop = BrowserTools(store, "iris", [])
        runtime = Runtime(store, ChatAgent(FakeModel()), desktop)
        run = await _request_handoff(runtime)
        await run.settle()
        (card,) = (await store.snapshot("s")).interactions
        key = {"action": "key", "key": "Tab", "request_id": "type"}
        pending = asyncio.create_task(takeover.live(store, card["id"], key, "test"))
        await entered.wait()
        automatic = ToolCall("e", "other", "r", "browser_read", {}, Replay.SAFE)
        assert (await desktop.start(automatic)).is_error
        await runtime.respond(card["id"], "done", {"decision": "done"})

        async def read() -> ToolOutcome:
            reading.set()
            return await desktop.start(automatic)

        read_task = asyncio.create_task(read())
        await reading.wait()
        await store.snapshot("s")
        release.set()
        await asyncio.gather(pending, read_task)
        assert received == ["key", "read"]
        await takeover.live(store, card["id"], key, "test")
        assert received == ["key", "read"]


async def test_recheck_skips_the_next_read_when_owner_took_over_during_judging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dqx.app import takeover
    from dqx.app.quarantine import Quarantine

    control = AsyncMock(return_value={"text": "current page"})
    monkeypatch.setattr(takeover, "control", control)
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        await Bots(store, "iris").setup("script", ["hand_over", "browser_click"])
        runtime = Runtime(
            store, ChatAgent(FakeModel()), BrowserTools(store, "iris", [])
        )
        turn, _ = await runtime.submit("a", "main", "check", "withdraw")
        run = await claim(runtime, turn.id)
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "name": "browser_click",
                    "id": ref,
                    "input": {"ref": ref},
                }
                for ref in ("one", "two")
            ]
        )
        for click in await store.tool_calls(run.turn):
            await store.mark(run.turn, click, ToolState.RUNNING)
        await store.release(run.turn)
        await (await claim(runtime, turn.id)).settle()
        assert len((await store.snapshot("a")).interactions) == 2

        async def during_check(*args: object) -> dict[str, bool]:
            await (await _request_handoff(runtime)).settle()
            return {"confirmed": False}

        judge = Mock(spec=Quarantine)
        judge.ask = AsyncMock(side_effect=during_check)
        await takeover.reconcile(store, runtime, judge)
        assert control.await_count == 1


async def test_launcher_disconnect_reports_unavailable() -> None:
    from tempfile import TemporaryDirectory

    from dqx.hands.browser import control

    async def disconnect(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        writer.close()
        await writer.wait_closed()

    with TemporaryDirectory() as folder:
        path = Path(folder) / "control.sock"
        async with await asyncio.start_unix_server(disconnect, path):
            with pytest.raises(OSError):
                await control("iris", [], {"action": "screenshot", "owner": True}, path)


@pytest.mark.parametrize("size", [8192, 8193])
async def test_cancel_after_browser_receipt_keeps_observation_and_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        desktop = BrowserTools(store, "dqx", [])
        runtime = Runtime(
            store, ChatAgent(FakeModel()), ToolExecutor(desktop, tmp_path)
        )
        turn, _ = await runtime.submit("s", "main", "request", "read the page")
        run = await claim(runtime, turn.id)
        response = {"text": "x" * (size - len(json.dumps({"text": ""})))}

        async def read(bot: str, hosts: list[str], action: Data, path: Path) -> Data:
            assert action == {"action": "read"}
            await runtime.cancel(turn.id, "cancel")
            return response

        monkeypatch.setattr("dqx.hands.browser.control", read)
        await run.reply(
            [{"type": "tool_use", "name": "browser_read", "id": "r", "input": {}}]
        )
        with pytest.raises(Stopped):
            await run.settle()
        events = await store.events_after("s", 0)
        assert [e.type for e in events].count("browser.updated") == 1
        assert events[-1].type == "turn.cancelled"
        (receipt,) = [e.data for e in events if e.type == "tool.result"]
        assert receipt["state"] == "SUCCEEDED"
        content = receipt["result"]["content"]
        assert len(content) <= 8192
        if size > 8192:
            path = tmp_path / "outputs" / (receipt["execution_id"] + ".txt")
            shown = content.split("\n[Full output", 1)[0]
            assert f"offset {len(shown)}." in content
            assert (
                path.name in content
                and json.loads(await asyncio.to_thread(path.read_text)) == response
            )
        else:
            assert json.loads(content) == response


@pytest.mark.parametrize(("in_place", "asked"), [(True, 0), (False, 1)])
async def test_recheck_never_trusts_a_page_changed_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool, asked: int
) -> None:
    from dqx.app import takeover
    from dqx.app.quarantine import Quarantine
    from dqx.harness.usage import Rates, Usage

    async def control(bot: str, hosts: list[str], action: Data, path: Path) -> Data:
        return {"text": "Withdrawn"} | ({"changedInPlace": True} if in_place else {})

    monkeypatch.setattr(takeover, "control", control)
    async with SQLiteStore(tmp_path, Clock()) as store:
        desktop = BrowserTools(store, "dqx", [])
        await Bots(store, "dqx").setup("script", ["browser_click"])
        runtime = Runtime(store, ChatAgent(FakeModel()), desktop)
        turn, _ = await runtime.submit("s", "main", "request", "withdraw")
        run = await claim(runtime, turn.id)
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "name": "browser_click",
                    "id": "r",
                    "input": {"ref": "x"},
                }
            ]
        )
        (call,) = await store.tool_calls(run.turn)
        await store.mark(run.turn, call, ToolState.RUNNING)
        await store.release(run.turn)
        await (await claim(runtime, turn.id)).settle()
        (card,) = (await runtime.snapshot("s")).interactions
        assert card["kind"] == "reconcile"
        model = FakeModel('{"confirmed":true}')
        await takeover.reconcile(
            store, runtime, Quarantine(model, Usage(store), Rates())
        )
        assert len(model.calls) == asked


@pytest.mark.parametrize(
    ("steps", "valid"),
    [
        ([{"action": "click", "ref": "e1"}], True),
        ([{"action": "type", "ref": "e1", "text": "a"}] * 20, True),
        ([{"action": "click", "ref": "e1"}] * 21, False),
        ([], False),
        ("click e1", False),
        ([{"action": "open", "url": "https://jobs.test/"}], False),
        ([{"action": "type", "ref": "e1"}], False),
        ([{"action": "click", "ref": "e1", "text": "a"}], False),
    ],
)
async def test_a_list_of_steps_is_checked_whole_before_any_of_it_runs(
    monkeypatch: pytest.MonkeyPatch, steps: object, valid: bool
) -> None:
    control = AsyncMock(return_value={"done": 1, "of": 2, "error": "x", "changes": ""})
    monkeypatch.setattr("dqx.hands.browser.control", control)
    browser = Browser("iris", [])
    assert browser.replay("browser_steps") == Replay.NEVER
    call = ToolCall("e", "t", "c", "browser_steps", {"steps": steps}, Replay.NEVER)
    outcome = await browser.start(call)
    assert control.await_count == valid
    # A list that stopped half way is an error that still says how far it got.
    assert outcome.is_error
    if valid:
        assert json.loads(outcome.content)["done"] == 1
    else:
        assert outcome.content.startswith("Nothing was done. ")


async def test_a_bad_step_is_named_so_that_it_can_be_corrected() -> None:
    steps = [{"action": "click", "ref": "e1"}, {"action": "type", "ref": "e2"}]
    call = ToolCall("e", "t", "c", "browser_steps", {"steps": steps}, Replay.NEVER)
    outcome = await Browser("iris", []).start(call)
    assert outcome.content == "Nothing was done. Step 2: type takes exactly ref, text."
