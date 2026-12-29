import os
import re
from collections.abc import Iterator, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from dqx.runtime.types import Block, Event, Message

# The owner's wall clock, as the model reads it in every request. One place for the
# whole process: schedules, quiet hours and temporary memories all read it here.
ZONE = ZoneInfo(os.environ.get("DQX_TIMEZONE") or "Asia/Singapore")
_PENDING = "Pending the owner's approval. This call has not run."
# What the model reads after an unusable reply. The reply itself is not shown:
# replaying leaked provider markup invites the same markup again.
_REJECTED = {
    True: "Your last reply was not run: it held a tool call that could not be read. "
    "Nothing was executed. Make the call again through the tool interface, or answer in plain text.",
    False: "Your last reply was not run: it tried to call a tool, but this reply cannot use tools. "
    "Nothing was executed. Answer the owner in plain text.",
}
_UNKNOWN = "Outcome unknown. This call may have run. Wait for owner confirmation."


def model_message(event: Event) -> Message:
    """Keep event metadata out of model requests and their size estimates."""
    return {"role": event.data["role"], "content": event.data["content"]}


def unanswered(events: Sequence[Event], turn: str) -> bool:
    """Whether a tool call made in this Turn has no result yet."""
    blocks = [
        block
        for event in events
        if event.turn == turn and event.type == "message.committed"
        for block in event.data["content"]
    ]
    return bool(
        {b["id"] for b in blocks if b["type"] == "tool_use"}
        - {b["tool_use_id"] for b in blocks if b["type"] == "tool_result"}
    )


_SAVED = re.compile(
    r"(?:\n\[Full output \(\d+ characters\) in (outputs/[\w.-]+\.txt)\. Use read_file\."
    # Results stored before a page was in reading order have one more sentence.
    r"(?: Preview\. Continue at offset \d+\. (?:Controls follow text\. )?"
    r"textTruncated=true means even the file lacks the tail\.)?"
    r"| \[Earlier output truncated\. Use read_file (outputs/[\w.-]+\.txt) offset=0\.)\]\Z"
)


def shortened(value: str, size: int) -> str:
    """Keep a saved result's locator. Its original continuation offset is now stale."""
    if match := _SAVED.search(value):
        path = match[1] or match[2]
        return (
            value[: min(size, match.start())]
            + f" [Earlier output truncated. Use read_file {path} offset=0.]"
        )
    return value[:size] + " [Earlier output truncated]"


def _sources(
    group: list[Event], messages: list[Message], allowance: int
) -> dict[str, int]:
    """Keep one recent successful observation per opened document.

    A long outline, a repeated skill or a later read of offsets should not
    silently displace the first document of a comparison. Reserve space for
    the last tool response too. The durable history remains unchanged.
    """
    opened = {
        e.data["call_id"]: e.data["arguments"]["url"]
        for e in group
        if e.type == "tool.requested"
        and e.data.get("name") == "browser_open"
        and isinstance(e.data.get("arguments", {}).get("url"), str)
    }
    kept: dict[str, int] = {}
    seen: set[str] = set()
    for message in reversed(messages):
        for block in reversed(message["content"]):
            if block["type"] != "tool_result" or block.get("is_error"):
                continue
            call = block["tool_use_id"]
            url = opened.get(call)
            if not url or url in seen or not isinstance(block["content"], str):
                continue
            seen.add(url)
            size = len(block["content"])
            if size <= allowance:
                kept[call] = size
                allowance -= size
    return kept


def is_screenshot(tool: str | None, value: str) -> bool:
    return tool in ("browser_screenshot", "cloud_desktop") and value.startswith(
        "data:image/png;base64,"
    )


def fold(
    events: Sequence[Event], turn: str, *, clock: bool = False, images: bool = True
) -> list[Message]:
    # A queued question may already be committed before the previous answer.
    groups: dict[str, list[Event]] = {}
    for event in events:
        if event.turn is not None:
            groups.setdefault(event.turn, []).append(event)
    messages: list[Message] = []
    for key, group in groups.items():
        start = len(messages)
        messages.extend(_turn(group))
        recall = next(
            (e.data["text"] for e in group if e.type == "context.recalled"), ""
        )
        if clock:
            queued = next((e for e in group if e.type == "turn.queued"), None)
            if queued:
                local = datetime.fromtimestamp(queued.at, ZONE)
                recall = (
                    f"Local time {local.isoformat()} Unix {queued.at} ({local:%A}, ISO weekday {local.isoweekday()})"
                    + ("\n" + recall if recall else "")
                )
        if recall and start < len(messages):
            first = messages[start]
            messages[start] = first | {
                "content": [{"type": "text", "text": recall}, *first["content"]]
            }
        # Preserve tool_use/result pairing while bounding retained payloads.
        source_tools = {
            e.data["call_id"]: e.data.get("name")
            for e in group
            if e.type == "tool.requested"
        }
        screens: set[str] = set()
        limit = 32768
        # Finishing a turn must not evict its sources on the next question.
        kept = _sources(group, messages[start:], limit * 3 // 4)
        remaining = limit - sum(kept.values())
        for msg in reversed(messages[start:]):
            blocks = []
            for block in reversed(msg["content"]):
                if block["type"] == "tool_result":
                    value = block["content"]
                    source = source_tools.get(block["tool_use_id"])
                    if isinstance(value, str) and is_screenshot(source, value):
                        if not images:
                            blocks.append(block | {"content": "[image omitted]"})
                            continue
                        # Keep a source tab and the resulting document together. With
                        # just one frame the model can alternate tabs indefinitely.
                        if source == "cloud_desktop":
                            if key != turn or len(screens) >= 2 or value in screens:
                                blocks.append(
                                    block
                                    | {
                                        "content": "Older or duplicate desktop frame omitted."
                                    }
                                )
                                continue
                            screens.add(value)
                        blocks.append(
                            block
                            | {
                                "content": [
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "base64",
                                            "media_type": "image/png",
                                            "data": value.split(",", 1)[1],
                                        },
                                    }
                                ]
                            }
                        )
                        continue
                    if (
                        not isinstance(value, str)
                        or block["tool_use_id"] in kept
                        or value in (_PENDING, _UNKNOWN)
                    ):
                        blocks.append(block)
                        continue
                    if len(value) > remaining:
                        block = block | {"content": shortened(value, remaining)}
                    remaining = max(0, remaining - len(value))
                blocks.append(block)
            if msg["role"] == "user":
                msg["content"] = list(reversed(blocks))
        if key == turn:
            return messages
    raise ValueError("missing turn input")


def _turn(events: Sequence[Event]) -> Iterator[Message]:
    calls: dict[str, str] = {}
    pending: dict[str, Block] = {}
    shown: dict[str, Block] = {}
    last: Message | None = None
    for event in events:
        data = event.data
        match event.type:
            case "reply.rejected":
                note: Block = {"type": "text", "text": _REJECTED[data["tools"]]}
                # A request always ends on user content. Extend it instead of
                # sending two user messages in a row.
                if last and last["role"] == "user":
                    last["content"].append(note)
                else:
                    last = {"role": "user", "content": [note]}
                    yield last
                continue
            case "tool.requested":
                calls[data["execution_id"]] = data["call_id"]
                continue
            case "tool.unknown":
                pending[calls[data["execution_id"]]] = {"content": _UNKNOWN}
                continue
            case "tool.result":
                pending[calls[data["execution_id"]]] = data["result"]
                continue
            case "message.committed" if data["role"] == "assistant":
                for block in data["content"]:
                    if block["type"] == "tool_use":
                        pending[block["id"]] = {"content": _PENDING}
                last = model_message(event)
                yield last
                continue
            case "message.committed":
                content = data["content"]
            case "turn.cancelled" | "turn.failed":
                # Keep the wire pairing without delivering an unapplied result.
                content = []
                reason = event.type.removeprefix("turn.")
                for call in pending:
                    pending[call] = {
                        "content": f"Turn {reason}. The action may have occurred. Do not retry.",
                        "is_error": True,
                    }
            case _:
                continue

        applied = {b["tool_use_id"]: b for b in content if b["type"] == "tool_result"}
        pending.update(applied)
        # A steer closes every tool_use on the wire. Future results for those
        # calls must be text, never a second tool_result for the same id.
        results, updates = [], []
        for call, outcome in pending.items():
            block = {"type": "tool_result", "tool_use_id": call, **outcome}
            if call not in shown:
                results.append(block)
            elif shown[call] != block:
                label = (
                    "Result of the approved call"
                    if shown[call]["content"] == _PENDING
                    and block.get("is_error") is False
                    else "Update for call"
                )
                updates.append(
                    {"type": "text", "text": f"{label} {call}: {block['content']}"}
                )
            shown[call] = block
        for call in applied:
            del pending[call]
        other = [b for b in content if b["type"] != "tool_result"]
        if blocks := results + updates + other:
            last = {"role": "user", "content": blocks}
            yield last
