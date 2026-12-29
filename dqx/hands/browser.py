import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from computer.protocol import SOCKET, exchange
from dqx.runtime.crash import crashpoint
from dqx.runtime.types import Replay, ToolCall, ToolOutcome

type Data = dict[str, Any]
ACTIONS = {
    "open": (
        (
            "Open an HTTP(S) page and read it: text and controls in reading order, one per line. "
            "[kfd12] marks something you can act on, whatever it looks like. The reference stays valid "
            "across later actions until the thing or the record it belongs to changes, and is then listed "
            "under a new one. Opening a page gives everything on it new references. ' = ' gives a field's "
            "value, ' -> ' a link's address, '(in: ...)' the record one of several like it belongs to. "
            "Later actions return only what changed as 'changes': '+' lines are new, '-' lines are gone, "
            "every other line still stands. When most of the page changed they return all of it as 'text'. "
            "For large results read the saved file with read_file offsets; check textTruncated before claiming coverage."
        ),
        ["url"],
    ),
    "read": (
        (
            "Read the whole page again, in the form browser_open returns it. Not needed after an action. "
            "To read a linked page, use browser_open with the link's address instead of clicking. "
            "For login or verification call hand_over."
        ),
        [],
    ),
    "click": (
        (
            "Click a reference, including form submission. "
            "A page can announce success before the site has saved anything. After a click that "
            "submits, withdraws, cancels or changes a record, browser_open the page that lists it "
            "and report only the state shown there."
        ),
        ["ref"],
    ),
    "type": (
        "Replace the text of a field. Never enter passwords or verification codes",
        ["ref", "text"],
    ),
    "select": ("Choose one of the options listed for a control", ["ref", "value"]),
    "scroll": ("Scroll vertically in pixels", ["dy"]),
    "screenshot": ("Capture the current page for visual inspection", []),
}
# A page decides what its own controls do, so nobody can say what these bring about.
_CONTROLS = {"click", "type", "select"}

# Actions on something the agent has read, so a list of them can be checked and
# approved as one. Opening another page would void every later reference.
STEPS = ("click", "type", "select")
# The browser hands back an unfinished list before the broker's 30 seconds are up.
MAX_STEPS = 20
_STEPS_TOOL: Data = {
    "name": "browser_steps",
    "description": (
        "Do several things on the current page in one call, in order: fill a form and save it, or tick "
        "several records. Prefer this whenever you already know the next two or more actions. Every "
        "reference must come from what you have read, so a control that only appears after a step, such "
        "as an open menu, needs another call. It stops at the first step whose control has changed or "
        "does not respond, or when time is short, and returns how many were done and what changed. "
        "browser_click's rule on checking what a site has saved applies here too."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_STEPS,
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": list(STEPS)},
                        "ref": {"type": "string"},
                        "text": {"type": "string", "description": "Only for type"},
                        "value": {"type": "string", "description": "Only for select"},
                    },
                    "required": ["action", "ref"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["steps"],
        "additionalProperties": False,
    },
    "powers": None,
}


def _problem(action: str, args: Data) -> str | None:
    """What is wrong with a call's arguments, so that the model can correct it."""
    if action == "steps":
        steps = args.get("steps")
        if set(args) != {"steps"} or not isinstance(steps, list):
            return "browser_steps takes a list called steps and nothing else"
        if not 0 < len(steps) <= MAX_STEPS:
            return f"steps must hold 1 to {MAX_STEPS} actions"
        for number, step in enumerate(steps, 1):
            if not isinstance(step, dict) or step.get("action") not in STEPS:
                return f"Step {number} needs an action: {', '.join(STEPS)}"
            rest = {k: v for k, v in step.items() if k != "action"}
            if problem := _problem(step["action"], rest):
                return f"Step {number}: {problem}"
        return None
    if action not in ACTIONS:
        return "Unknown browser action"
    keys = ACTIONS[action][1]
    if set(args) != set(keys) or any(
        type(v) is not (int if k == "dy" else str) for k, v in args.items()
    ):
        return f"{action} takes exactly {', '.join(keys) or 'no arguments'}"
    return None


async def control(
    bot: str, hosts: list[str], action: Data, path: Path = SOCKET
) -> Data:
    return await exchange({"bot": bot, "hosts": hosts, "action": action}, path)


class Browser:
    def __init__(
        self, bot: str, hosts: list[str], *, vision: bool = False, path: Path = SOCKET
    ) -> None:
        self.bot = bot
        self.hosts = hosts
        self.path = path
        self.vision = vision

    @property
    def definitions(self) -> list[Data]:
        return [
            {
                "name": "browser_" + name,
                "description": desc,
                "input_schema": {
                    "type": "object",
                    "properties": {
                        k: {"type": "integer" if k == "dy" else "string"} for k in keys
                    },
                    "required": keys,
                    "additionalProperties": False,
                },
                "powers": None if name in _CONTROLS else [],
            }
            for name, (desc, keys) in ACTIONS.items()
            if name != "screenshot" or self.vision
        ] + [_STEPS_TOOL]

    def replay(self, name: str) -> Replay:
        return (
            Replay.SAFE
            if name in ("browser_read", "browser_screenshot")
            else Replay.NEVER
        )

    async def query(self, call: ToolCall) -> None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        action = call.name.removeprefix("browser_")
        args = call.arguments
        if problem := _problem(action, args):
            return ToolOutcome(f"Nothing was done. {problem}.", True)
        if action == "open":
            try:
                url = urlsplit(args["url"])
                if (
                    url.scheme not in ("http", "https")
                    or not url.hostname
                    or url.username
                    or url.password
                ):
                    raise ValueError
            except ValueError:
                return ToolOutcome("Expected a public HTTP(S) URL", True)
        if action == "screenshot" and not self.vision:
            return ToolOutcome("Visual input disabled", True)
        try:
            response = await control(
                self.bot, self.hosts, {"action": action, **args}, self.path
            )
        except (OSError, ValueError):
            if self.replay(call.name) == Replay.NEVER:
                raise
            return ToolOutcome("Browser unavailable", True)
        crashpoint("browser.executed")
        if "error" in response:
            # A refused action also says what the page looks like now.
            response.pop("actionFailed", None)
            content = (
                response["error"]
                if len(response) == 1
                else json.dumps(response, ensure_ascii=False)
            )
            return ToolOutcome(content, True)
        if action == "screenshot":
            return ToolOutcome("data:image/png;base64," + response["image"])
        return ToolOutcome(json.dumps(response, ensure_ascii=False))
