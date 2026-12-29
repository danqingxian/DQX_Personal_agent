"""One task through browser-use as WebArena-Infinity ships it.

Same contract as `dqx_arm`. This follows the repository's BrowserUseAgent, with
its text-only setting, and differs from it in four ways:
- the browser binary is the one every arm uses;
- the step limit goes to `run`, where browser-use reads it. The repository
  passes it to the constructor, which ignores it;
- the judge that grades a finished run is off. A lighter check of every claimed
  success cannot be turned off: it is the last call of each run, and it overwrites
  the agent's own report, so what the agent claimed has to be read from `answer`;
- telemetry and the download of browser extensions are off.
"""

import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

for switch in ("ANONYMIZED_TELEMETRY", "BROWSER_USE_CLOUD_SYNC"):
    os.environ[switch] = "false"

import httpx
from browser_use import Agent, BrowserSession  # pyright: ignore[reportMissingImports]
from browser_use.browser import session  # pyright: ignore[reportMissingImports]
from browser_use.llm.openai.chat import (  # pyright: ignore[reportMissingImports]
    ChatOpenAI,
)

from evals.infinity.meter import Meter

type Data = dict[str, Any]
FLAGS = ["--disable-gpu", "--disable-software-rasterizer", "--disable-extensions"]
spent = {"page_seconds": 0.0, "tool_seconds": 0.0}


def timed[**P, T](
    key: str, call: Callable[P, Awaitable[T]]
) -> Callable[P, Awaitable[T]]:
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        started = time.monotonic()
        try:
            return await call(*args, **kwargs)
        finally:
            spent[key] += time.monotonic() - started

    return wrapped


async def main() -> None:
    task = json.load(sys.stdin)
    folder = Path(task["folder"])
    model, _, effort = task["model"].rstrip(")").partition("(")
    meter = Meter(folder, task["limit"], asyncio.CancelledError("Call limit"))
    llm = ChatOpenAI(
        model=model,
        base_url=task["proxy"] + "/v1",
        api_key=os.environ["PROXY_API_KEY"],
        reasoning_effort=effort,
        # Unlisted models get a temperature instead of an effort.
        reasoning_models=[model],
        http_client=httpx.AsyncClient(transport=meter, timeout=120),
    )
    session.BrowserSession.get_browser_state_summary = timed(
        "page_seconds", session.BrowserSession.get_browser_state_summary
    )
    Agent.multi_act = timed("tool_seconds", Agent.multi_act)
    browser = BrowserSession(
        headless=True,
        keep_alive=True,
        args=FLAGS,
        executable_path=task["chromium"],
        enable_default_extensions=False,
        user_data_dir=str(folder / "profile"),
    )
    await browser.start()
    page = await browser.get_current_page()
    assert page
    await page.goto(task["url"])
    await asyncio.sleep(1)
    agent = Agent(
        task=task["prompt"],
        llm=llm,
        browser_session=browser,
        use_vision=False,
        use_judge=False,
        # The meter may hold a refused call for longer than the 60 s it allows.
        llm_timeout=task["timeout"],
        step_timeout=task["timeout"],
        save_conversation_path=str(folder / "conversations"),
    )
    end = "finished"
    started = time.monotonic()
    try:
        async with asyncio.timeout(task["timeout"]) as meter.deadline:
            await agent.run(max_steps=task["limit"])
    except TimeoutError:
        end = "timeout"
    except asyncio.CancelledError:
        # An ordinary error would be retried and slept on by the OpenAI client.
        end = "limit"
    seconds = time.monotonic() - started - meter.paused
    history = agent.history
    history.save_to_file(folder / "history.json")
    await asyncio.sleep(1)
    version = await browser.cdp_client.send.Browser.getVersion()
    await browser.kill()
    names = [name for name in history.action_names() if name != "done"]
    if end == "finished" and not history.is_done():
        end = "limit"
    result = {
        "end": end,
        "seconds": seconds,
        "paused": meter.paused,
        "answer": (history.final_result() or "")[-2000:],
        "claimed": bool(history.is_done() and history.is_successful()),
        "actions": len(names),
        "tools": {name: names.count(name) for name in dict.fromkeys(names)},
        "error": next((e for e in reversed(history.errors()) if e), None),
        "browser": version["product"].rpartition("/")[2],
    }
    print(json.dumps(result | spent, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
