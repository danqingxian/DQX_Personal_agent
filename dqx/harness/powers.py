"""What this request's tools can do once the reply is over, stated to the model.

A model promises "I'll check tomorrow" when nothing tells it that nobody will be
running tomorrow. The tool list answers that question, so the statement is
compiled from it and changes with it; nobody has to keep a second list in step.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class Power(StrEnum):
    """Something a reply can promise and only a tool can keep."""

    LATER = "later"
    WATCH = "watch"
    REMEMBER = "remember"
    TELL_OWNER = "tell_owner"
    CONTACT = "contact"


_MEANING = {
    Power.LATER: "do anything at a later time",
    Power.WATCH: "notice when something happens",
    Power.REMEMBER: "remember anything for a later conversation",
    Power.TELL_OWNER: "message the user after this reply",
    Power.CONTACT: "contact anyone other than the user",
}


def declared(tool: Mapping[str, Any]) -> frozenset[Power] | None:
    """What the tool's provider says it can do after the reply, or None if it has not said."""
    powers = tool.get("powers")
    return None if powers is None else frozenset(map(Power, powers))


def boundary(
    tools: Mapping[str, frozenset[Power] | None],
    kept: Mapping[Power, str] | None = None,
) -> str:
    """The promises these tools can keep, and the ones nothing here can keep.

    A tool mapped to None has not said what it can do: a click does whatever the
    page behind it does. While one is offered, nothing is ruled out, because the
    model would refuse what that tool can in fact do. kept says, for a power that
    needs no call here, what holds anyway.
    """
    lines = ["You stop running when this reply ends."]
    missing = []
    for power, meaning in _MEANING.items():
        if names := sorted(
            name for name, powers in tools.items() if powers and power in powers
        ):
            lines.append(f"To {meaning}, call {' or '.join(names)} in this reply.")
        elif kept and power in kept:
            lines.append(kept[power])
        else:
            missing.append(meaning)
    if missing and None not in tools.values():
        lines.append(f"Nothing here can {', '.join(missing)}.")
    lines.append(
        "So never offer or promise what is not possible, and never say something "
        "is set, saved or sent unless a tool confirmed it in this reply. "
        "Say what you cannot do in one sentence, then give the user what gets "
        "them closest now."
    )
    return " ".join(lines)
