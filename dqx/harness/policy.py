import json
import re
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import Any, Literal, NamedTuple
from urllib.parse import urlsplit

from computer.protocol import (
    DISPLAY_ACTIONS,
    LOCAL_DISPLAY_ACTIONS,
    LOCAL_PROJECT_ACTIONS,
    PROJECT_ACTIONS,
    desktop_action,
)
from dqx.harness.deadline import deadline
from dqx.public_web import public_address
from dqx.runtime.types import Approval, Decision, Event, InvalidCommand, ToolCall, Turn

from .context import group_turn, window

type Action = Literal["allow", "ask", "deny"]


class Rule(NamedTuple):
    clean: Action
    tainted: Action
    outward: bool
    reads_external: bool = False


_PAGE_ACTIONS = {
    "browser_click",
    "browser_type",
    "browser_select",
    "browser_steps",
    "browser_scroll",
    "browser_screenshot",
}

# Viewing a page on a listed host cannot change anything there.
_VIEW_ACTIONS = {"browser_scroll", "browser_screenshot"}

# Account queries go only to the owner's provider. Replies still taint the window.
# The owner trusts listed hosts to receive URLs the model chooses, so opening and
# fetching them stays silent after external content. Clicks, typing and selects
# stay behind approval everywhere: any click can submit a form, and injected text
# on a listed job site could otherwise send an application.
RULES = {
    "hand_over": Rule("allow", "allow", False, True),
    "browser_read": Rule("allow", "allow", False, True),
    "browser_open": Rule("allow", "ask", True, True),
    **{name: Rule("ask", "ask", True, True) for name in _PAGE_ACTIONS},
    "delegate": Rule("allow", "ask", outward=True, reads_external=True),
    "mail_changes": Rule("deny", "deny", False),
    "track_reply": Rule("ask", "ask", outward=True),
    "revise_reply": Rule("ask", "ask", outward=True),
    "watch_add": Rule("ask", "deny", outward=True),
    # An owner's request to track something must still work after the thread has
    # read a page or a mail; the card shows the title and state before it opens.
    "item_open": Rule("allow", "ask", outward=True),
    "item_update": Rule("allow", "ask", outward=True),
    "item_close": Rule("allow", "ask", outward=True),
    "plan_set": Rule("allow", "ask", outward=True),
    # It carries a number, not text, and a separate check decides. Evidence nearly always
    # comes from outside, so asking the owner each time would teach them to tap yes.
    "step_done": Rule("allow", "allow", outward=False),
    "follow_up": Rule("allow", "ask", outward=True),
    "schedule": Rule("ask", "ask", outward=True),
    "web_search": Rule("allow", "ask", outward=True, reads_external=True),
    "fetch_url": Rule("allow", "ask", outward=True, reads_external=True),
    "read_file": Rule("allow", "allow", outward=False, reads_external=True),
    "rank_jobs": Rule("allow", "allow", outward=False, reads_external=True),
    "write_file": Rule("allow", "ask", outward=True),
    "send_email": Rule("ask", "ask", outward=True),
    "remember": Rule("allow", "ask", outward=True),
    "forget": Rule("allow", "deny", outward=True),
    "recall": Rule("allow", "allow", outward=False),
    "load_skill": Rule("allow", "allow", outward=False),
    "mail_search": Rule("allow", "allow", outward=False, reads_external=True),
    "mail_read": Rule("allow", "allow", outward=False, reads_external=True),
    "mail_send": Rule("ask", "ask", outward=True),
    "mail_save_draft": Rule("allow", "ask", outward=True),
    "calendar_list": Rule("allow", "allow", outward=False, reads_external=True),
    "calendar_create": Rule("ask", "ask", outward=True),
    "calendar_update": Rule("ask", "ask", outward=True),
    "calendar_delete": Rule("ask", "ask", outward=True),
    "shell": Rule("ask", "deny", outward=True, reads_external=True),
    "python": Rule("ask", "deny", outward=True, reads_external=True),
}

# After a crash in the middle of one of these, reading the calendar shows whether
# it happened. Sent mail has no such read here, so it still waits for the owner.
OBSERVERS: dict[str, frozenset[str]] = {
    name: frozenset({"calendar_list"})
    for name in ("calendar_create", "calendar_update", "calendar_delete")
}

# For configured MCP tools and a computer's own tools, which DQX has no rule for.
_DEFAULT = Rule("ask", "deny", outward=True, reads_external=True)

_SEVERITY: tuple[Action, ...] = ("allow", "ask", "deny")


def stricter(a: Rule, b: Rule) -> Rule:
    """The rule that, column by column, takes whichever of a and b allows less."""

    def worse(x: Action, y: Action) -> Action:
        return y if _SEVERITY.index(y) > _SEVERITY.index(x) else x

    return Rule(
        worse(a.clean, b.clean),
        worse(a.tainted, b.tainted),
        a.outward or b.outward,
        a.reads_external or b.reads_external,
    )


def manifest_rules(history: Sequence[Event], turn: str) -> dict[str, Rule]:
    """The rules the bot's computer declared for its tools when the turn was queued."""
    return next(
        (_declared(e) for e in history if e.turn == turn and e.type == "turn.queued"),
        {},
    )


def _declared(queued: Event) -> dict[str, Rule]:
    # Recovery must judge a call by the manifest it was proposed under, not
    # by whatever the computer reports now, so only the snapshot counts.
    computer = queued.data.get("computer")
    if not computer:
        return {}
    return {tool["name"]: Rule(**tool["rule"]) for tool in computer["tools"]}


def _reads_external(name: str, declared: dict[str, Rule]) -> bool:
    rules = [rule for rule in (RULES.get(name), declared.get(name)) if rule]
    # Nobody vouches for an undeclared tool's output.
    return not rules or any(rule.reads_external for rule in rules)


# The run's immutable history predates records made during this model call.
# Use the actual decision input until the runtime refreshes its history.
shown: ContextVar[tuple[str, bool] | None] = ContextVar("shown", default=None)


def tainted(turn: str, events: Sequence[Event]) -> bool:
    latest = shown.get()
    return latest[1] if latest and latest[0] == turn else external(events)


def reason(events: Sequence[Event]) -> str | None:
    retained, summary = window(events)
    if summary and summary["tainted"]:
        return "summary"
    return direct_reason(retained)


def direct_reason(events: Sequence[Event]) -> str | None:
    outside: dict[str, str] = {}
    declared: dict[str | None, dict[str, Rule]] = {}
    for event in events:
        data = event.data
        if event.type == "turn.queued":
            declared[event.turn] = _declared(event)
        elif event.type == "tool.requested":
            if _reads_external(data["name"], declared.get(event.turn, {})):
                outside[data["execution_id"]] = data["name"]
        elif event.type == "tool.result" and data["execution_id"] in outside:
            return outside[data["execution_id"]]
        elif event.type in {"memory.recalled", "context.recalled"} and data["external"]:
            return "memory"
        elif event.type == "turn.tainted" and data["reason"] in {
            "watch",
            "mail",
            "group",
            "peer",
            "item",
            "delegation",
            "harness",
        }:
            return data["reason"]
    return None


def external(events: Sequence[Event]) -> bool:
    return reason(events) is not None


def from_peer(history: Sequence[Event], turn: str) -> bool:
    return any(
        e.turn == turn and e.type == "turn.tainted" and e.data["reason"] == "peer"
        for e in history
    )


def from_harness(history: Sequence[Event], turn: str) -> bool:
    return any(
        e.turn == turn and e.type == "turn.tainted" and e.data["reason"] == "harness"
        for e in history
    )


def notice_only(history: Sequence[Event], turn: str) -> bool:
    return any(
        e.turn == turn and e.type == "watch.triggered" and e.data["item"] is None
        for e in history
    )


def reply_plan(history: Sequence[Event], turn: str) -> str | None:
    return next(
        (
            e.data["execution_id"]
            for e in history
            if e.turn == turn
            and e.type == "tool.requested"
            and e.data["name"] in ("track_reply", "revise_reply")
        ),
        None,
    )


def awaiting_owner(
    history: Sequence[Event], turn: str, before: str | None = None
) -> bool:
    """A steer may ask for clarification, but cannot approve or supersede a card."""
    pending = set()
    for event in history:
        if event.turn != turn:
            continue
        # On recovery, a sibling's approval may already be durable. Only
        # an interaction open when this intent was committed constrains it.
        if (
            before
            and event.type == "tool.requested"
            and event.data["execution_id"] == before
        ):
            break
        if event.type == "interaction.requested" and event.data["kind"] in (
            "approval",
            "reconcile",
        ):
            pending.add(event.data["id"])
        if event.type == "interaction.resolved":
            pending.discard(event.data["id"])
    return bool(pending)


def transferred(history: Sequence[Event], turn: str) -> bool:
    return any(
        e.turn == turn and e.type == "item.updated" and e.data["revision"] == 1
        for e in history
    )


def _page_url(history: Sequence[Event]) -> str | None:
    # browser.updated carries no URL. Match opens by execution id in completion
    # order, without trusting a pending intent or a page the owner took over.
    pending: dict[str, str] = {}
    url = None
    for event in history:
        data = event.data
        if event.type == "browser.control" or (
            pending and event.type in {"turn.cancelled", "turn.failed"}
        ):
            pending.clear()
            url = None
        elif event.type == "tool.requested" and data["name"] == "browser_open":
            pending[data["execution_id"]] = data["arguments"].get("url", "")
        elif event.type == "tool.result" and data["execution_id"] in pending:
            target = pending.pop(data["execution_id"])
            url = target if data["state"] == "SUCCEEDED" else None
    return None if pending else url


# The page inside a result. A preview is cut JSON, so its string may have no end.
_REST = r'((?:[^"\\\n]|\\(?:u[0-9a-f]{4}|[^u\n]))*)("?)'
_PAGE = re.compile(r'"(text|changes)": "' + _REST)
# A later part of one, read back from its file, starts in the middle.
_PART = re.compile(r"\A()(?!\{)" + _REST)
_ROLE = re.compile(
    r"^(?:button|checkbox|combobox|gridcell|link|listbox|menuitem(?:checkbox|radio)?|option"
    r"|radio|searchbox|slider|spinbutton|switch|tab|textbox|treeitem) "
)
_NAME_LIMIT = 200

_VERBS = {"click": "点击", "type": "填写", "select": "选择"}
_UNREAD = "没有读到的控件"


def _target(history: Sequence[Event], args: Mapping[str, Any]) -> str | None:
    """What a page action touches, for the approval card. A list has a line for every step.

    A name is always one line, so a page cannot write a step of its own.
    """
    steps = args.get("steps")
    if not isinstance(steps, list):
        return _named(history, args["ref"]) or _UNREAD if "ref" in args else None
    said = []
    for number, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            return None
        verb = _VERBS.get(str(step.get("action")), "?")
        name = _named(history, step.get("ref")) or _UNREAD
        value = step.get("text", step.get("value"))
        more = "" if value is None else "：" + "\n    ".join(str(value).splitlines())
        said.append(f"{number}. {verb} {name}{more}")
    return "\n".join(said)


def _named(history: Sequence[Event], ref: object) -> str | None:
    """The line the agent read behind a reference.

    A control inside a clickable record sits deeper than the record's own line.
    """
    if not isinstance(ref, str) or not ref:
        return None
    mark = f"[{ref}] "
    for event in reversed(history):
        content = event.data.get("result", {}).get("content")
        if event.type != "tool.result" or not isinstance(content, str):
            continue
        if mark not in content:
            continue
        lines = _page_lines(content)
        depth = [len(line) - len(line.lstrip()) for line in lines]
        for at, line in enumerate(lines):
            if not line.lstrip().startswith(mark):
                continue
            above = range(at - 1, -1, -1)
            record = next((n for n in above if depth[n] < depth[at]), None)
            name = _described(line)
            if not depth[at]:
                return name
            # A result can be cut between a record and what is in it.
            inside = (
                "它在哪条记录里没有读到"
                if record is None
                else _described(lines[record])
            )
            return f"{name}（{inside}）"
    return None


def _page_lines(content: str) -> list[str]:
    """The lines of a page the agent was shown, without those that were gone by then.

    Reads what is left of a cut result, or a part of one read back from its file. The
    line at a cut may name only half of a control, so it is left out.
    """
    page = _PAGE.search(content) or _PART.search(content)
    if not page:
        return []
    kind, text, closed = page.groups()
    try:
        lines = json.loads(f'"{text}"', strict=False).split("\n")
    except json.JSONDecodeError:
        # Another tool's result, which only looks like a page.
        return []
    if not closed:
        lines.pop()
    if not kind:
        lines = lines[1:]
    if kind == "changes" or (
        not kind and all(line[:2] in ("+ ", "- ", "  ") for line in lines)
    ):
        lines = [line[2:] for line in lines if not line.startswith("- ")]
    return lines


def _described(line: str) -> str:
    """A page's line as the owner reads it. What tells a control from others like it comes last."""
    text = re.sub(r"^\[[a-z]+\d+\] ?", "", line.lstrip())
    if text.startswith("combobox "):
        text = text.rsplit(" (options: ", 1)[0]
    text = _ROLE.sub("", text + " ").strip()
    if not text or text.startswith("(in: "):
        text = f"没有名字的控件 {text}".strip()
    if len(text) <= _NAME_LIMIT:
        return text
    return text[: _NAME_LIMIT // 2] + "…" + text[-_NAME_LIMIT // 2 :]


def _allowlisted(url: object, hosts: Sequence[str]) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and parsed.hostname in hosts
    except ValueError:
        return False


def _web_context(history: Sequence[Event], turn: str) -> bool:
    # All intents in the current reply are visible before the first call.
    # Older page results may still influence a follow-up or its summary.
    retained, summary = window(history)
    scope = retained
    if summary and summary["tainted"]:
        # Compaction excludes any earlier tainted summary. Only the latest
        # summarized range and the retained turns can still carry a page.
        boundaries = [
            e.data["through"] for e in history if e.type == "context.compacted"
        ]
        start = boundaries[-2] if len(boundaries) > 1 else 0
        scope = [e for e in history if e.id > start]
    pages = set()
    for e in scope:
        data = e.data
        # Resuming hand_over returns the live page, even when no browser_*
        # call opened it in this thread.
        if e.type == "tool.requested" and (
            data["name"] in {"fetch_url", "web_search", "hand_over", "cloud_desktop"}
            or data["name"].startswith("browser_")
        ):
            if e.turn == turn:
                return True
            pages.add(data["execution_id"])
        if (
            e.type == "tool.result"
            and data["execution_id"] in pages
            and data.get("state") != "DENIED"
            # Error descriptions can themselves carry text from the page.
            and data.get("result", {}).get("content") != ""
        ):
            return True
    return False


def _own_desktop(turn: Turn, history: Sequence[Event], name: str | None) -> bool:
    if not name or (turn.session, turn.thread) != ("main", "main"):
        return False
    queued = next(
        (e.data for e in history if e.turn == turn.id and e.type == "turn.queued"), {}
    )
    bot = queued.get("bot", {})
    origin = next(
        (
            e.data.get("origin")
            for e in history
            if e.turn == turn.id and e.type == "message.committed"
        ),
        None,
    )
    return (
        bot.get("name") == name
        and "cloud_desktop" in bot.get("tools", [])
        and "page" not in queued
        and bot.get("harness", "dqx") == "dqx"
        and origin == "owner"
        and not group_turn(history, turn.id)
    )


def _public_task(turn: Turn, history: Sequence[Event]) -> bool:
    # Even another tool in the same proposed batch may bring in private
    # content. Don't let a page turn a private lookup into an outbound request.
    retained, _ = window(history)
    private = {
        "mail_read",
        "mail_search",
        "calendar_list",
        "read_file",
        "recall",
        "hand_over",
    }
    for event in retained:
        if (
            event.type == "turn.tainted"
            and event.turn == turn.id
            and event.data["reason"] in {"mail", "watch", "harness", "peer", "group"}
        ):
            return False
        if event.type == "tool.requested":
            name = event.data["name"]
            if name in private or name.startswith(("mac_", "mcp_")):
                return False
    return True


def _desktop_decision(call: ToolCall, public: bool) -> Decision:
    args = call.arguments
    action = desktop_action(args)
    if action not in DISPLAY_ACTIONS and action not in PROJECT_ACTIONS:
        return "deny"
    if action in LOCAL_DISPLAY_ACTIONS or action in LOCAL_PROJECT_ACTIONS:
        return "allow"
    # click resolves only to a native tab shortcut or a checked GET.
    # Literal mouse and keyboard events can commit an external action.
    if public and (
        action in ("click", "install")
        or (action == "open_url" and public_address(args.get("url")))
    ):
        return "allow"
    if action == "confirm_click" and (
        not isinstance(args.get("effect"), str) or not args["effect"].strip()
    ):
        return "deny"
    return Approval("always")


class Policy:
    def __init__(
        self,
        configured: frozenset[str] = frozenset(),
        *,
        desktop_bot: str | None = None,
    ) -> None:
        self.configured = configured
        self.desktop_bot = desktop_bot

    def decide(self, call: ToolCall, turn: Turn, history: Sequence[Event]) -> Decision:
        manifest = manifest_rules(history, turn.id)
        decision = self._decide(call, turn, history, manifest)
        # An external harness reads what DQX never sees, so its turns get the
        # tainted column even where a host allowlist would otherwise allow.
        harness = from_harness(history, turn.id)
        declared = manifest.get(call.name)
        if declared is None and not harness:
            return decision
        limit = RULES.get(call.name, _DEFAULT)
        if declared is not None:
            limit = stricter(limit, declared)
        return _clamp(decision, limit, harness or tainted(turn.id, history))

    def _decide(
        self,
        call: ToolCall,
        turn: Turn,
        history: Sequence[Event],
        manifest: dict[str, Rule],
    ) -> Decision:
        hosts = []
        page = None
        for event in history:
            if (
                event.turn == turn.id
                and event.type == "turn.queued"
                and (bot := event.data.get("bot"))
            ):
                page = event.data.get("page")
                hosts = bot["hosts"]
                if call.name not in bot["tools"] and call.name not in manifest:
                    return "deny"
                if call.name == "track_reply" or (
                    call.name == "watch_add" and call.arguments.get("kind") == "mail"
                ):
                    required = {"mail_read", "mail_search"}
                    if call.name == "track_reply" and "draft_to" in call.arguments:
                        required.add("mail_save_draft")
                    if not required.issubset(bot["tools"]):
                        return "deny"
                if call.name == "watch_add" and (
                    (
                        call.arguments.get("kind") == "mcp"
                        and "calendar_list" not in bot["tools"]
                    )
                    or (
                        call.arguments.get("kind") == "page"
                        and "fetch_url" not in bot["tools"]
                    )
                ):
                    return "deny"
                break
        if (
            from_peer(history, turn.id)
            or notice_only(history, turn.id)
            or transferred(history, turn.id)
            or awaiting_owner(history, turn.id, call.execution_id)
        ):
            return "deny"
        # An entire conditional proposal stands alone. No sibling may save
        # the draft early or work around a refusal in a later model step.
        plan = reply_plan(history, turn.id)
        if plan and (
            plan != call.execution_id
            or any(
                e.turn == turn.id
                and e.type == "message.committed"
                and e.data["role"] == "assistant"
                and any(
                    b["type"] == "tool_use" and b["id"] == call.call_id
                    for b in e.data["content"]
                )
                and sum(b["type"] == "tool_use" for b in e.data["content"]) != 1
                for e in history
            )
        ):
            return "deny"
        frozen = next(
            (
                e.data["draft"]
                for e in history
                if e.turn == turn.id and e.type == "reply.draft"
            ),
            None,
        )
        if frozen is not None:
            return (
                "allow"
                if call.name == "mail_save_draft" and call.arguments == frozen
                else "deny"
            )
        if turn.session == "pages":
            # These are capabilities fixed at acceptance, independent of the
            # bot's chat permissions. No fallback to configured MCP tools.
            if not page:
                return "deny"
            args = call.arguments
            if page["worker"]:
                return "allow" if call.name.startswith("mcp_4_desk_") else "deny"
            if call.name == "read_material":
                return (
                    "allow"
                    if args.get("project") == page["id"]
                    and args.get("source") in page["sources"]
                    else "deny"
                )
            if call.name == "page_delegate":
                return (
                    "allow"
                    if args.get("to") in page["targets"] and args.get("wait") is True
                    else "deny"
                )
            if (
                call.name == "save_page"
                and set(args) == {"page"}
                and isinstance(args["page"], dict)
            ):
                return "allow"
            return "deny"
        if call.name in {"cloud_desktop", "fetch_url", "web_search"}:
            desktop = _own_desktop(turn, history, self.desktop_bot)
            public = desktop and _public_task(turn, history)
            args = call.arguments
            if call.name == "cloud_desktop":
                if not desktop:
                    return "deny"
                return _desktop_decision(call, public)
            if desktop:
                if not public:
                    return Approval("always")
                if call.name == "web_search":
                    query = args.get("query")
                    if (
                        isinstance(query, str)
                        and re.fullmatch(r"[\w .,+()#/-]{1,140}", query)
                        and not re.search(
                            r"\d{9}|[A-Za-z0-9]{28,}|password|secret|令牌|密码|验证码",
                            query,
                            re.IGNORECASE,
                        )
                    ):
                        return "allow"
                    return Approval("always")
                if public_address(args.get("url")):
                    return "allow"
                return Approval("always")
        if call.name in {"mail_search", "mail_read", "calendar_list"} and _web_context(
            history, turn.id
        ):
            return Approval("always")
        if call.name == "watch_add":
            source = call.arguments.get("kind")
            # Private reads have no URL chosen by untrusted text. A new page
            # target in a tainted context must be listed or supplied by its owner.
            if source == "mail" or (
                source == "mcp" and call.arguments.get("tool") == "calendar_list"
            ):
                return Approval("always")
            if source == "page":
                url = call.arguments.get("url")
                supplied = (
                    isinstance(url, str)
                    and bool(url)
                    and any(
                        e.turn == turn.id
                        and e.type == "message.committed"
                        and e.data.get("origin") == "owner"
                        and any(
                            b["type"] == "text"
                            and url
                            in re.findall(
                                r"""https?://[^\s，。！？、；：‘’“”<>"'\[\]()（）]+""",
                                b["text"],
                            )
                            for b in e.data["content"]
                        )
                        for e in history
                    )
                )
                if supplied or _allowlisted(url, hosts):
                    return Approval("always")
        if call.name == "browser_open":
            try:
                if urlsplit(str(call.arguments.get("url", ""))).hostname not in hosts:
                    return Approval("always")
            except ValueError:
                return "deny"
            return "allow"
        if call.name == "fetch_url" and _allowlisted(call.arguments.get("url"), hosts):
            return "allow"
        if call.name in _VIEW_ACTIONS and _allowlisted(_page_url(history), hosts):
            return "allow"
        rule = RULES.get(call.name)
        if not rule:
            if call.name not in self.configured and call.name not in manifest:
                return "deny"
            rule = _DEFAULT
        untrusted = tainted(turn.id, history)
        action = rule.tainted if untrusted else rule.clean
        # A member may be answering the owner but still be reading a peer's
        # suggestions. Show the actual private query before executing it.
        if (
            call.name
            in {
                "recall",
                "read_file",
                "mail_search",
                "mail_read",
                "calendar_list",
                "rank_jobs",
            }
            and untrusted
            and action == "allow"
            and group_turn(history, turn.id)
        ):
            return Approval("tainted")
        if action == "ask":
            # Authority to start or move a time-bounded action cannot
            # remain available after that proposed time has passed.
            until = None
            if (
                call.name == "track_reply"
                or (
                    call.name == "revise_reply"
                    and call.arguments.get("action") == "reschedule"
                )
                or (call.name == "follow_up" and "deadline" in call.arguments)
            ):
                try:
                    until = deadline(call.arguments, turn.updated_at)
                except InvalidCommand:
                    return "deny"
            return Approval(
                "always" if rule.clean == "ask" else "tainted",
                until,
                _target(history, call.arguments)
                if call.name in _PAGE_ACTIONS
                else None,
            )
        return action


def _clamp(decision: Decision, limit: Rule, untrusted: bool) -> Decision:
    """Tighten a decision to what the limit permits; never loosen it."""
    action = limit.tainted if untrusted else limit.clean
    if action == "deny":
        return "deny"
    if action == "ask" and decision == "allow":
        return Approval("always" if limit.clean == "ask" else "tainted")
    return decision
