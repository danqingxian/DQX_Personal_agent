import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from dqx.app.bots import Bots
from dqx.app.cloud import Cloud
from dqx.app.cloud_tools import DesktopTools
from dqx.app.http import create_app
from dqx.hands.cloud import Display
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.harness.policy import Policy
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Approval, Replay, RequestIdConflict, ToolCall
from tests.fake import FakeModel
from tests.test_http import AUTH
from tests.test_runtime import Clock, FlakyAgent

PNG = b"\x89PNG\r\n\x1a\n" + b"a" * 32000


def proposal(action: str) -> ToolCall:
    return ToolCall(
        "exec",
        "turn",
        "call",
        "cloud_desktop",
        {"action": action, "key": "enter"},
        Replay.NEVER,
    )


async def test_takeover_forbids_old_frame_and_duplicate_commands(
    tmp_path: Path,
) -> None:
    actions = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            actions.append(request.url.path)
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, content=PNG)

    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://desk"
        ) as client,
    ):
        cloud = Cloud(store, Display(client), tmp_path)
        runtime = Runtime(store, FlakyAgent(0))
        tools = DesktopTools(cloud)
        assert (await tools.start(proposal("press"))).is_error
        await tools.start(proposal("look"))
        state = await cloud.switch(runtime, "take", 0, "user")
        assert (await tools.start(proposal("press"))).is_error
        assert await cloud.switch(runtime, "take", 0, "user") == state
        with pytest.raises(RequestIdConflict):
            await cloud.switch(runtime, "late", 0, "dqx")
        released = await cloud.switch(runtime, "release", state["revision"], "dqx")
        assert await cloud.switch(runtime, "take", 0, "user") == released
        assert (await tools.start(proposal("press"))).is_error
        assert actions == []


def look(key: str) -> Reply:
    return Reply(
        [
            {
                "type": "tool_use",
                "name": "cloud_desktop",
                "id": key,
                "input": {"action": "look"},
            }
        ],
        "tool_use",
        {},
    )


async def test_park_recover_resume_and_keep_last_two_distinct_screens(
    tmp_path: Path,
) -> None:
    clock = Clock()
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=PNG + bytes([len(calls)]))

    model = FakeModel(look("first"), look("second"), look("third"), "done")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://desk"
    ) as client:
        async with SQLiteStore(tmp_path, clock) as store:
            await Bots(store, "dqx").setup("script", ["cloud_desktop"])
            cloud = Cloud(store, Display(client), tmp_path)
            actor = ChatAgent(model, checkpoint=cloud.checkpoint)
            runtime = Runtime(store, actor)
            state = await cloud.switch(runtime, "take", 0, "user")
            async with runtime:
                await runtime.submit("main", "main", "submit", "use the desktop")
                async with asyncio.timeout(4):
                    async for e in runtime.subscribe("main", 0):
                        if getattr(e, "type", "") == "turn.waiting":
                            break
            assert not model.calls
        async with SQLiteStore(tmp_path, clock) as store:
            await Bots(store, "dqx").setup("script", ["cloud_desktop"])
            cloud = Cloud(store, Display(client), tmp_path)
            assert (await cloud.state()) == state
            registry = Registry(DesktopTools(cloud))
            policy = Policy(desktop_bot="dqx")
            actor = ChatAgent(model, registry.definitions, checkpoint=cloud.checkpoint)
            runtime = Runtime(store, actor, ToolExecutor(registry, tmp_path), policy)
            await cloud.switch(runtime, "give", state["revision"], "dqx")
            turn = (await store.open_turns())[0]
            history = await store.thread_events("main", "main")
            assert (
                policy.decide(proposal("look"), replace(turn, thread="other"), history)
                == "deny"
            )
            assert Policy().decide(proposal("press"), turn, history) == "deny"
            assert isinstance(
                policy.decide(proposal("typing"), turn, history), Approval
            )
            assert policy.decide(proposal("look"), turn, history) == "allow"
            async with runtime:
                async with asyncio.timeout(4):
                    async for e in runtime.subscribe("main", 0):
                        if getattr(e, "type", "") in ("turn.succeeded", "turn.failed"):
                            break
            assert calls == ["/v2/computer/screenshot"] * 3
            parts = [
                block["content"]
                for msg in model.calls[-1]
                for block in msg["content"]
                if block["type"] == "tool_result"
            ]
            assert len(parts) == 3 and isinstance(parts[0], str)
            assert parts[2][0]["type"] == "image" and parts[1] != parts[2]
            assert parts[1][0]["type"] == "image"
            assert len(parts[1][0]["source"]["data"]) > 8192


async def test_screen_and_remote_input_require_owner_auth(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store, httpx.AsyncClient() as client:
        cloud = Cloud(store, Display(client), tmp_path)
        runtime = Runtime(store, FlakyAgent(0))
        app = create_app(
            runtime,
            hashlib.sha256(b"test-only").hexdigest(),
            cloud=cloud,
            additional_digest=hashlib.sha256(b"second").hexdigest(),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api:
            assert (await api.get("/api/desktop?screen=1")).status_code == 401
            assert (await api.post("/api/desktop/ticket")).status_code == 401
            assert (
                await api.get(
                    "/api/desktop", headers={"Authorization": "Bearer second"}
                )
            ).status_code == 200
            assert (
                await api.get(
                    "/api/desktop", headers={"Authorization": "Bearer missing"}
                )
            ).status_code == 401
            assert (
                await api.post("/api/desktop/ticket", headers=AUTH)
            ).status_code == 409
            assert (
                await api.post(
                    "/api/desktop/control",
                    headers=AUTH,
                    json={"owner": "user", "revision": 0, "request_id": "test"},
                )
            ).status_code == 200
            response = await api.post("/api/desktop/ticket", headers=AUTH)
            assert response.json()["ticket"] in cloud.tickets
            await cloud.switch(
                runtime, "back", (await cloud.state())["revision"], "dqx"
            )
            assert not cloud.tickets


async def test_terminal_newlines_and_unsupported_hotkeys(tmp_path: Path) -> None:
    import json

    requests = []

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, content=PNG)
        requests.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(
        base_url="http://desk", transport=httpx.MockTransport(handle)
    ) as http:
        display = Display(http)
        assert (await display.perform({"action": "hotkey", "keys": "alt+\\"})).is_error
        assert (await display.perform({"action": "press", "key": "\\"})).is_error
        assert not requests
        assert not (
            await display.perform({"action": "typing", "text": "Tea\r\n\nCost"})
        ).is_error
        assert requests == [
            (
                "/v2/computer/actions/batch",
                {
                    "actions": [
                        {"action_type": "TYPING", "text": "Tea"},
                        {"action_type": "PRESS", "key": "Enter"},
                        {"action_type": "PRESS", "key": "Enter"},
                        {"action_type": "TYPING", "text": "Cost"},
                    ]
                },
            )
        ]


@pytest.mark.parametrize("interrupted", [False, True])
async def test_approval_resumes_only_from_a_screen_seen_after_the_last_handoff(
    tmp_path: Path, interrupted: bool
) -> None:
    calls = []

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, content=PNG)
        calls.append(req.url.path)
        return httpx.Response(200, json={"success": True})

    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        httpx.AsyncClient(
            base_url="http://desk", transport=httpx.MockTransport(handle)
        ) as http,
    ):
        await Bots(store, "dqx").setup("script", ["cloud_desktop"])
        cloud = Cloud(store, Display(http), tmp_path)

        def boot(model: FakeModel) -> Runtime:
            registry = Registry(DesktopTools(cloud))
            return Runtime(
                store,
                ChatAgent(model, registry.definitions, checkpoint=cloud.checkpoint),
                ToolExecutor(registry, tmp_path),
                Policy(desktop_bot="dqx"),
            )

        press = look("second")
        press.content[0]["input"] = {"action": "press", "key": "Enter"}
        async with asyncio.timeout(8):
            async with boot(FakeModel(look("first"), press)) as runtime:
                await runtime.submit(
                    "main", "main", "submit", "inspect then press enter"
                )
                async for e in runtime.subscribe("main", 0):
                    if getattr(e, "type", "") == "turn.waiting":
                        break
                history = await store.thread_events("main", "main")
                card = next(
                    e.data["id"] for e in history if e.type == "interaction.requested"
                )
                if interrupted:
                    human = await cloud.switch(runtime, "take", 0, "user")
                    await cloud.switch(runtime, "give", human["revision"], "dqx")
            async with boot(FakeModel("done")) as runtime:
                await runtime.respond(card, "approve", {"decision": "approve"})
                async for e in runtime.subscribe("main", 0):
                    if getattr(e, "type", "") == "turn.succeeded":
                        break
            assert calls == ([] if interrupted else ["/v2/computer/actions"])


async def test_a_question_about_an_open_card_is_answered_during_a_takeover(
    tmp_path: Path,
) -> None:
    """The model has no tools while a card waits, so it need not wait for the desktop."""
    desk = httpx.MockTransport(lambda _: httpx.Response(200, content=PNG))
    async with (
        asyncio.timeout(8),
        SQLiteStore(tmp_path, Clock()) as store,
        httpx.AsyncClient(base_url="http://desk", transport=desk) as http,
    ):
        await Bots(store, "dqx").setup("script", ["cloud_desktop"])
        cloud = Cloud(store, Display(http), tmp_path)
        registry = Registry(DesktopTools(cloud))
        press = look("second")
        press.content[0]["input"] = {"action": "press", "key": "Enter"}
        model = FakeModel(look("first"), press, "It sends the form.")
        async with Runtime(
            store,
            ChatAgent(model, registry.definitions, checkpoint=cloud.checkpoint),
            ToolExecutor(registry, tmp_path),
            Policy(desktop_bot="dqx"),
        ) as runtime:
            await runtime.submit("main", "main", "1", "inspect then press enter")
            waits = 0
            async for e in runtime.subscribe("main", 0):
                kind = getattr(e, "type", "")
                assert kind not in {"turn.failed", "run.interrupted"}
                if kind != "turn.waiting":
                    continue
                waits += 1
                if waits == 2:
                    break
                await cloud.switch(runtime, "take", 0, "user")
                await runtime.submit("main", "main", "2", "what does enter do?")
        history = await store.thread_events("main", "main")
    assert "It sends the form." in str(history[-3:])
    assert not any(e.type == "interaction.resolved" for e in history)


async def test_unchanged_frame_still_notifies_owner_changes(tmp_path: Path) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, content=b"\xff\xd8frame")
    )
    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        httpx.AsyncClient(transport=transport, base_url="http://screen") as client,
    ):
        cloud = Cloud(store, Display(client), tmp_path)
        runtime = Runtime(store, FlakyAgent(0))
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest(), cloud=cloud)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as api:
            first = (await api.get("/api/desktop?screen=1")).json()
            assert first["image"].startswith("data:image/jpeg")
            await cloud.switch(runtime, "take", 0, "user")
            next_frame = (
                await api.get(
                    "/api/desktop", params={"screen": "1", "seen": first["frame"]}
                )
            ).json()
            assert next_frame["owner"] == "user" and "image" not in next_frame


async def test_public_work_is_uninterrupted_but_private_reads_and_submission_are_gated(
    tmp_path: Path,
) -> None:
    from dqx.runtime.types import Event

    async with SQLiteStore(tmp_path, Clock()) as store:
        await Bots(store, "dqx").setup(
            "script", ["cloud_desktop", "fetch_url", "web_search", "mail_send"]
        )
        await store.accept_turn(
            "main", "main", "report", "Research a public source and prepare a report."
        )
        (turn,) = await store.open_turns()
        history = list(await store.thread_events("main", "main"))
        gate = Policy(desktop_bot="dqx")

        def event(kind: str, **data: object) -> Event:
            return Event(len(history) + 1, "main", "main", turn.id, kind, 0, data)

        def decide(name: str = "cloud_desktop", **args: object) -> object:
            return gate.decide(
                replace(proposal("look"), name=name, turn=turn.id, arguments=args),
                turn,
                history,
            )

        history.append(event("turn.tainted", reason="summary"))
        history.append(
            event(
                "tool.requested",
                name="cloud_desktop",
                execution_id="look",
                arguments={"action": "look"},
            )
        )
        history.append(event("tool.result", execution_id="look", state="SUCCEEDED"))
        source = "https://docs.python.org/3/library/asyncio.html"
        assert decide("web_search", query="Python asyncio docs") == "allow"
        assert decide("fetch_url", url=source) == "allow"
        assert decide(action="open_url", url=source) == "allow"
        assert decide(action="click", x=220, y=44) == "allow"
        assert decide(action="scroll", dx=0, dy=4) == "allow"
        assert decide(action="present", text="<h1>Draft</h1>") == "allow"
        assert isinstance(
            decide(action="confirm_click", x=45, y=100, effect="Send form"), Approval
        )
        assert decide(action="restore", project="demo") == "deny"
        assert decide(action="write", path="main.py", text="print(1)") == "allow"
        assert decide(action="typing", path="src/app.js", text="foo()") == "allow"
        assert decide(action="run", command="python3 main.py") == "allow"
        assert (
            decide(action="install", manager="npm", packages="esbuild@0.25.12")
            == "allow"
        )
        assert decide(action="preview", path="index.html") == "allow"
        assert isinstance(decide("mail_send", to="team@localhost"), Approval)
        assert isinstance(decide(action="hotkey", keys="ctrl+v"), Approval)
        assert isinstance(decide(action="press", key="Return"), Approval)
        assert isinstance(decide(action="typing", text="rm notes"), Approval)
        for url in [
            "https://example.org/delete/1",
            "https://example.org/?token=abc",
            "https://user:@example.org/",
            "https://example.org/checkout",
        ]:
            assert isinstance(decide(action="open_url", url=url), Approval)
            assert isinstance(decide("fetch_url", url=url), Approval)
        history.append(
            event("tool.requested", name="mail_read", execution_id="private")
        )
        assert isinstance(decide("fetch_url", url=source), Approval)
        assert isinstance(decide("web_search", query="From this email"), Approval)
        assert isinstance(
            decide(action="install", manager="pip", packages="colorama==0.4.6"),
            Approval,
        )
        assert decide(action="run", command="python3 main.py") == "allow"


async def test_click_navigates_by_verified_tab_or_href_and_never_dispatches_a_raw_click() -> (
    None
):
    import json

    requests = []
    href = "https://docs.python.org/3/"

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/nodes"):
            role = req.url.params["role"]
            node = {
                "role": role,
                "node_id": "a::1.4:/org/a11y/atspi/accessible/18",
                "states": ["enabled", "visible", "showing"],
                "source": "native_a11y",
                "bounds": {
                    "x": 10,
                    "y": 40 if role == "page tab" else 200,
                    "width": 200,
                    "height": 24,
                },
                "attributes": {"class": "Tab", "posinset": "2"}
                if role == "page tab"
                else {"tag": "a"},
            }
            return httpx.Response(
                200, json={"success": True, "data": {"nodes": [node]}}
            )
        if req.url.path.endswith("/exec"):
            return httpx.Response(
                200, json={"success": True, "data": {"output": href, "exit_code": 0}}
            )
        if req.method == "POST":
            requests.append(json.loads(req.content))
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, content=PNG)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://desk"
    ) as client:
        display = Display(client)

        async def click(x: int, y: int) -> bool:
            return not (
                await display.perform({"action": "click", "x": x, "y": y})
            ).is_error

        assert await click(52, 44)
        assert requests.pop() == {"action_type": "HOTKEY", "keys": ["ctrl", "2"]}
        assert await click(35, 210)
        assert requests.pop()["args"][-1] == href
        href = "https://example.org/unsubscribe?person=123"
        assert not await click(35, 210)
        assert not await click(190, 46)
        assert not await click(520, 210)
        assert (
            await display.perform(
                {
                    "action": "present",
                    "text": "<meta content='1;url=https://example.org' http-equiv='refresh'>",
                }
            )
        ).is_error
        assert not requests


async def test_http_snapshot_loads_historical_frames_on_demand_only_for_the_owner(
    tmp_path: Path,
) -> None:
    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=PNG)),
            base_url="http://screen",
        ) as screen,
    ):
        await Bots(store, "dqx").setup("script", ["cloud_desktop"])
        cloud = Cloud(store, Display(screen), tmp_path)
        registry = Registry(DesktopTools(cloud))
        runtime = Runtime(
            store,
            ChatAgent(FakeModel(look("screen"), "done"), registry.definitions),
            ToolExecutor(registry, tmp_path),
            Policy(desktop_bot="dqx"),
        )
        async with runtime:
            await runtime.submit("main", "main", "first", "Inspect the screen")
            async with asyncio.timeout(5):
                async for e in runtime.subscribe("main", 0):
                    if getattr(e, "type", "") == "turn.succeeded":
                        break
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
            ),
            base_url="http://test",
        ) as client:
            path = "/api/sessions/main"
            compact = (
                await client.get(path + "/snapshot?media=deferred", headers=AUTH)
            ).json()
            original = (await client.get(path + "/snapshot", headers=AUTH)).json()

            def image(snapshot: dict) -> str:
                return next(
                    b["content"]
                    for m in snapshot["messages"]
                    for b in m["content"]
                    if b["type"] == "tool_result"
                )

            assert len(image(compact)) < 64 and len(image(original)) > len(PNG)
            _, event, index = image(compact).split(":")
            route = f"/frames/{event}/{index}"
            assert (await client.get(path + route)).status_code == 401
            assert (
                await client.get("/api/sessions/other" + route, headers=AUTH)
            ).status_code == 404
            assert (await client.get(path + route, headers=AUTH)).json()[
                "image"
            ] == image(original)


async def test_project_typing_never_hits_foreground_and_takeover_cancels_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any

    from dqx.app import cloud_tools as module

    pending = asyncio.Event()
    release = asyncio.Event()
    requests = []
    posted = []

    def respond(request: httpx.Request) -> httpx.Response:
        posted.append(request.url.path)
        if request.method == "POST":
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, content=PNG)

    async def execute(payload: dict[str, Any], path: Path) -> dict[str, Any]:
        requests.append(payload)
        if payload["action"]["action"] == "preview":
            pending.set()
            await release.wait()
            return {"ok": True, "output": "<script>window.name='active'</script>"}
        return {"ok": True, "output": "Saved app"}

    def step(action: str, **args: str) -> Reply:
        reply = look(action)
        reply.content[0]["input"] = {"action": action, **args}
        return reply

    monkeypatch.setattr(module, "exchange", execute)
    model = FakeModel(
        step("typing", project="demo", path="index.html", text="project"),
        step("preview", project="demo", path="index.html"),
        "done",
    )
    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://desk"
        ) as client,
    ):
        await Bots(store, "dqx").setup("script", ["cloud_desktop"])
        cloud = Cloud(store, Display(client), tmp_path)
        registry = Registry(DesktopTools(cloud, tmp_path / "control.sock"))
        actor = ChatAgent(model, registry.definitions, checkpoint=cloud.checkpoint)
        runtime = Runtime(
            store, actor, ToolExecutor(registry, tmp_path), Policy(desktop_bot="dqx")
        )
        async with runtime, asyncio.timeout(5):
            await runtime.submit("main", "main", "project", "Build an application")
            await pending.wait()
            state = await cloud.switch(runtime, "take", 0, "user")
            await cloud.switch(runtime, "return", state["revision"], "dqx")
            release.set()
            async for e in runtime.subscribe("main", 0):
                if getattr(e, "type", "") == "turn.succeeded":
                    break
        assert requests == [
            {
                "project": "demo",
                "action": {
                    "action": "write",
                    "project": "demo",
                    "path": "index.html",
                    "text": "project",
                },
            },
            {
                "project": "demo",
                "action": {
                    "action": "preview",
                    "project": "demo",
                    "path": "index.html",
                },
            },
        ]
        assert not posted


async def test_handback_requires_a_successful_look_before_new_input(
    tmp_path: Path,
) -> None:
    from tests.test_items import claim

    requests = []
    frames = iter([httpx.Response(503), httpx.Response(200, content=PNG)])

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return next(frames)

    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://desk"
        ) as client,
    ):
        await Bots(store, "dqx").setup("script", ["cloud_desktop"])
        cloud = Cloud(store, Display(client), tmp_path)
        runtime = Runtime(
            store, FlakyAgent(0), DesktopTools(cloud), Policy(desktop_bot="dqx")
        )
        turn, _ = await runtime.submit(
            "main", "main", "request", "Continue after handback"
        )
        run = await claim(runtime, turn.id)
        taken = await cloud.switch(runtime, "take", 0, "user")
        await cloud.switch(runtime, "give", taken["revision"], "dqx")
        assert await cloud.checkpoint(run)
        await run.reply(look("offline").content)
        await run.settle()
        assert await cloud.checkpoint(run)
        sibling = look("scroll").content[0] | {
            "input": {"action": "scroll", "dx": 0, "dy": 3}
        }
        await run.reply([*look("online").content, sibling])
        await run.settle()
        assert not await cloud.checkpoint(run)
        assert requests == ["/v2/computer/screenshot"] * 2
