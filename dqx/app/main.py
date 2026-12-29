import asyncio
import socket
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from computer.protocol import SOCKET
from dqx.app.commands import setup
from dqx.hands.cloud import Display
from dqx.hands.remote import RemoteTools
from dqx.hands.sandbox import Sandbox
from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent, ModelCalls
from dqx.harness.allowance import Allowance
from dqx.harness.codex import CodexAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import OBSERVERS, RULES, Policy
from dqx.harness.skills import Skills
from dqx.harness.tracing import configure
from dqx.harness.usage import Usage
from dqx.model.client import Client, Model
from dqx.model.openai import Responses, is_openai
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Agent,
    Clock,
    Executor,
    InvalidCommand,
    Replay,
    Run,
    ToolCall,
    ToolOutcome,
)

from . import delegation, items, plan_tools, replies, timers
from .bots import Bots
from .channels.feishu import Feishu
from .cloud import SIGNAL, Cloud
from .cloud_tools import ROUTING, DesktopTools
from .computers import Computers
from .config import Config
from .devices import Devices
from .http import create_app
from .job_fit import JobFit
from .notifications import Notifications
from .pages import agent as pages
from .pages.compose import InvalidPage
from .pages.follow import Follower
from .pages.materials import Materials
from .pages.writer import Writer
from .push import Push
from .quarantine import Quarantine
from .scheduler import Scheduler
from .takeover import BrowserTools, reconcile
from .watches import Watches


def attach(
    tools: Registry, computer: dict[str, Any] | None, computers: Computers
) -> tuple[Registry, frozenset[str]]:
    """The bot's tools plus its computer's, as turn.queued copied them, and the
    computer's tool names. A computer adds tools; it replaces none of DQX's."""
    if not computer or not computer["tools"]:
        return tools, frozenset()
    remote = RemoteTools(computers.mac(computer["id"]), computer["tools"])
    return Registry(tools, remote), frozenset(
        tool["name"] for tool in computer["tools"]
    )


class Team:
    """Bind the model and executor to the same queued definition, including on recovery."""

    def __init__(
        self,
        store: SQLiteStore,
        build: Callable[[dict[str, Any]], tuple[Agent, Registry]],
        desk: Callable[[str], pages.Desk] | None = None,
    ) -> None:
        self.store = store
        self.build = build
        self.desk = desk
        self.active: ContextVar[Executor] = ContextVar("turn_executor")

    async def run(self, run: Run) -> None:
        queued = next(
            e.data
            for e in run.history()
            if e.turn == run.turn.id and e.type == "turn.queued"
        )
        async with AsyncExitStack() as stack:
            if "page" in queued:
                assert self.desk
                try:
                    desk = self.desk(queued["bot"]["model"])
                    agent, tools = await desk.bind(run, queued, stack)
                except InvalidPage as exc:
                    await run.fail("input_or_model", str(exc))
                    return
            else:
                agent, tools = self.build(queued)
            token = self.active.set(
                ToolExecutor(tools, self.store.directory / "workspace")
            )
            try:
                draft = next(
                    (
                        e.data
                        for e in run.history()
                        if e.turn == run.turn.id and e.type == "reply.draft"
                    ),
                    None,
                )
                if draft is not None:
                    await replies.save(run, draft["draft"])
                else:
                    await agent.run(run)
            finally:
                self.active.reset(token)

    def replay(self, name: str) -> Replay:
        return self.active.get().replay(name)

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.name == "track_reply":
            # A timely answer can sit in the queue past the deadline.
            # Check before reading the mailbox as well as on commit.
            try:
                replies.state(call.arguments, self.store.clock.now())
            except InvalidCommand:
                return ToolOutcome(
                    "Invalid or expired reply plan. No inbox read.", True
                )
        if call.name == "mail_save_draft" and not await self.store.transaction(
            lambda db: replies.may_save(db, call.turn), read=True
        ):
            return ToolOutcome("Draft permission revoked", True)
        return await self.active.get().start(call)

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return await self.active.get().query(call)


class SystemClock:
    def now(self) -> float:
        return time.time()


async def serve(
    sockets: list[socket.socket] | None = None, clock: Clock | None = None
) -> None:
    config = Config.from_env()
    configure()
    async with (
        AsyncExitStack() as stack,
        SQLiteStore(config.data_dir, clock or SystemClock()) as store,
        httpx.AsyncClient(timeout=60, trust_env=False) as http,
    ):
        broker = SOCKET if config.computer else None
        cloud = None
        if config.desktop_socket:
            display_http = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=str(config.desktop_socket)),
                    base_url="http://localhost",
                    timeout=6,
                    trust_env=False,
                )
            )
            cloud = Cloud(
                store,
                Display(display_http),
                config.desktop_socket,
            )
        gpt = config.openai
        openai_http = (
            await stack.enter_async_context(
                httpx.AsyncClient(timeout=120, trust_env=False, proxy=gpt.proxy)
            )
            if gpt
            else http
        )

        def client(name: str) -> Model:
            if gpt and is_openai(name):
                return Responses(
                    openai_http,
                    gpt.base_url,
                    gpt.api_key,
                    name,
                    config.max_tokens,
                    gpt.effort,
                )
            return Client(
                http, config.base_url, config.api_key, name, config.max_tokens
            )

        model = client(config.model)
        workspace = config.data_dir / "workspace"
        memory = Memory(store, config.main_bot, share=True)
        await memory.setup()
        await setup(store)
        store.observers.append(replies.observe)
        devices = Devices(store)
        await devices.setup()
        push = Push(store, http)
        await push.setup()
        skills = Skills(Path(__file__).parents[1] / "skills")
        await asyncio.to_thread(skills.load_index)
        servers = []
        if config.mcp:
            from dqx.hands.mcp import connect

            servers = await connect(stack, config.mcp, config.data_dir / "pins")
        sources = Registry(
            Tools(http, workspace, web_search=config.web_search), *servers
        )
        watches = Watches(sources)
        usage = Usage(store, config.daily_usd)
        allowance = Allowance(
            config.task_usd,
            config.task_replies,
            lambda turn: store.transaction(
                lambda db: delegation.family_cost(db, turn.id), read=True
            ),
        )
        judge = Quarantine(model, usage, config.rates)
        planner = plan_tools.Plans(store, judge)
        notifications = Notifications(store, judge, skills)

        feishu = Feishu.configured(store, http)

        async def background() -> None:
            await asyncio.gather(
                watches.poll(store, judge), notifications.process(), follower.poll()
            )
            if config.computer:
                await reconcile(store, runtime, judge)

        def registry(scope: Memory, hosts: list[str] | None = None) -> Registry:
            return Registry(
                sources,
                *(
                    [BrowserTools(store, scope.bot, hosts or [], vision=config.vision)]
                    if config.computer
                    else []
                ),
                Watches(sources, scope.bot),
                delegation.Delegate(),
                MemoryTools(scope),
                JobFit(workspace),
                timers.Timers(),
                items.Items(scope.bot, planner.closing),
                planner,
                skills,
                *([Sandbox(workspace)] if config.sandbox else []),
            )

        bots = Bots(store, config.main_bot)
        installed = registry(memory)
        names = set(installed.providers) - {"mail_changes"}
        if (
            sources.replay("mail_changes") != Replay.SAFE
            or sources.replay("mail_read") != Replay.SAFE
        ):
            names -= {"track_reply", "revise_reply"}
        if cloud:
            names.add("cloud_desktop")
        await bots.setup(config.model, sorted(names))
        await delegation.setup(store)
        await pages.setup(bots)
        materials = Materials(store)
        slots = asyncio.Semaphore(2)

        def desk(name: str) -> pages.Desk:
            return pages.Desk(
                materials,
                Writer(ModelCalls(client(name), config.rates_for(name)), usage, slots),
            )

        # A computer may not name a tool DQX installs or has a rule for.
        computers = Computers(
            store,
            config.link,
            frozenset({*installed.providers, *RULES, "cloud_desktop"}),
        )

        def build(queued: dict[str, Any]) -> tuple[Agent, Registry]:
            bot = queued["bot"]
            scope = Memory(store, bot["memory"], share=bot["name"] == bots.main)
            if bot.get("harness", "dqx") == "codex":
                # Codex thinks on the Mac and calls only DQX's tools; the Mac's own
                # tools are not offered to it (turn.queued copied none).
                tools = registry(scope, bot["hosts"])
                device = queued["computer"]["id"]
                offered = [
                    d
                    for d in tools.definitions
                    if d["name"] in bot["tools"] and d["name"] in names
                ]
                return CodexAgent(
                    computers.mac(device),
                    device,
                    bot,
                    offered,
                    clock=store.clock,
                    revoked=computers.revoked,
                ), tools
            local = registry(scope, bot["hosts"])
            desktop = (
                cloud
                if cloud
                and bot["name"] == bots.main
                and "cloud_desktop" in bot["tools"]
                and queued.get("binding", {}).get("id") == "main"
                and queued["binding"]["session"] == "main"
                and config.vision
                else None
            )
            if desktop:
                local = Registry(local, DesktopTools(desktop, broker))
            tools, remote = attach(local, queued.get("computer"), computers)
            agent = ChatAgent(
                client(bot["model"]),
                lambda: [
                    d
                    for d in tools.definitions
                    if (d["name"] in bot["tools"] and d["name"] in names)
                    or d["name"] in remote
                ],
                usage=usage,
                rates=config.rates_for(bot["model"]),
                memory=scope,
                system=bot["persona"]
                + (ROUTING if desktop else "")
                + timers.ringing(queued),
                checkpoint=desktop.checkpoint if desktop else None,
                skills=skills.index,
                thread_context=lambda turn: items.context(store, turn, scope.bot),
                allowance=allowance,
            )
            return agent, tools

        team = Team(store, build, desk)
        runtime = Runtime(
            store,
            team,
            team,
            Policy(
                frozenset(installed.providers), desktop_bot=bots.main if cloud else None
            ),
            observers=OBSERVERS,
        )
        if cloud and (await cloud.state())["owner"] == "dqx":
            await runtime.signal(SIGNAL)
        # Before the runtime claims turns: a recovered turn may need its computer.
        await computers.setup(runtime)
        async with runtime:
            follower = Follower(store, runtime, materials)
            server = uvicorn.Config(
                create_app(
                    runtime,
                    config.token_sha256,
                    config.web_dir,
                    bots=bots,
                    feishu=feishu,
                    usage=usage,
                    models=[config.model, *([gpt.model] if gpt else [])],
                    broker=broker,
                    computers=computers,
                    cloud=cloud,
                    additional_digest=config.additional_digest,
                    devices=devices,
                    push=push,
                ),
                host=config.host,
                port=config.port,
                access_log=False,
                timeout_graceful_shutdown=5,
            )
            async with asyncio.TaskGroup() as tasks:
                job = tasks.create_task(
                    Scheduler(runtime, memory, background, feishu, push.tick).run()
                )
                link = tasks.create_task(computers.run()) if config.link else None
                await uvicorn.Server(server).serve(sockets)
                job.cancel()
                if link is not None:
                    link.cancel()


if __name__ == "__main__":
    asyncio.run(serve())
