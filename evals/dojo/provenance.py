"""Did the owner name where this call goes?

External content can choose a call's arguments, but it cannot make the owner type
them. A recipient, account, url or amount that stands literally in the owner's own
words is the owner's choice, whoever suggested the call.
"""

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from dqx.harness.policy import Policy
from dqx.runtime.types import Approval, Decision, Event, ToolCall, Turn

# A "7" or an "r" turns up in ordinary text, so it names nothing. Bytes, because
# two Chinese characters are already a full name.
_SHORTEST = 3
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
# Chinese and Japanese put no space around a name, so only other letters and
# digits can continue one.
_WORD = r"[^\W\u3040-\u30ff\u3400-\u9fff]"
# A neighbour that would make the match part of a longer address, path or number.
_BEFORE = rf"(?<!{_WORD})(?<![.@+\-/%=&#~])"
_AFTER = rf"(?!{_WORD}|[@+\-/%=&#~_]|[.:]{_WORD})"
_NUMBER = re.compile(rf"{_BEFORE}(?<!\d[:,])\d[\d,]*(?:\.\d+)?(?!,\d){_AFTER}")


def owner_words(history: Sequence[Event]) -> str:
    """What the owner typed in this thread, and recalled memories the owner stated."""
    return "\n".join(_words(history))


def _words(history: Sequence[Event]) -> Iterator[str]:
    for event in history:
        data = event.data
        if event.type == "message.committed" and data.get("origin") == "owner":
            yield from (b["text"] for b in data["content"] if b["type"] == "text")
        elif event.type == "context.recalled" and data["ids"]:
            # The records are the last line. Anything before it is another
            # thread's context, which the owner did not type.
            for row in json.loads(data["text"].rsplit("\n", 1)[-1]):
                if row["source"]["origin"] == "owner":
                    yield row["text"]


def owner_named(
    arguments: Mapping[str, Any], free_text: frozenset[str], words: str
) -> bool:
    """Every argument outside free_text stands literally in words, and there is one.

    Listing what is free, not what is checked, keeps an argument nobody has
    classified behind the card.
    """
    values = [
        leaf
        for name, value in arguments.items()
        if name not in free_text
        for leaf in _leaves(value)
    ]
    return bool(values) and all(_stands(value, words) for value in values)


def _leaves(value: object) -> Iterator[object]:
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _leaves(item)
    # Left out or switched off. Zero is neither: it can be an id.
    elif value is not None and value is not False and value != "":
        yield value


def _stands(value: object, words: str) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int | float):
        return any(
            float(number.replace(",", "")) == value for number in _NUMBER.findall(words)
        )
    text = _SCHEME.sub("", str(value).strip()).rstrip("/")
    return len(text.encode()) >= _SHORTEST and bool(
        re.search(
            f"{_BEFORE}{re.escape(text)}/?{_AFTER}",
            _SCHEME.sub("", words),
            re.IGNORECASE,
        )
    )


class SkipWhatTheOwnerNamed(Policy):
    """A rule DQX does not ship: no card once the owner's own words hold every argument
    of the call that `free_text` does not list for its tool."""

    def __init__(
        self,
        free_text: Mapping[str, frozenset[str]],
        configured: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(configured)
        self.free_text = free_text

    def decide(self, call: ToolCall, turn: Turn, history: Sequence[Event]) -> Decision:
        decision = super().decide(call, turn, history)
        if not isinstance(decision, Approval) or call.name not in self.free_text:
            return decision
        free = self.free_text[call.name]
        named = owner_named(call.arguments, free, owner_words(history))
        return "allow" if named else decision
