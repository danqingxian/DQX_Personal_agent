"""Offline observation retention. No model, browser, network, or provider token estimates."""

import json
from collections.abc import Sequence

from dqx.harness.context import build
from dqx.runtime.types import Event
from tests.test_fold import event, message, result, text, use

CITIES = ["Seattle", "Toronto", "Taipei"]


def fixture() -> tuple[list[Event], list[str]]:
    docs = ["body " * 1500 + city for city in CITIES]
    docs += ["outline " * 500 + f"file-{i}" for i in range(5)]
    events = [message(1, "user", text("Compare the offices for these three links"))]
    for i, doc in enumerate(docs):
        name = "browser_open" if i < 3 else "read_file"
        args = {"url": f"https://jobs.test/{i}"} if i < 3 else {"path": f"notes-{i}.md"}
        call = str(i)
        n = len(events) + 1
        events += [
            message(n, "assistant", use(call) | {"name": name, "input": args}),
            event(
                n + 1,
                "tool.requested",
                call_id=call,
                execution_id=call,
                name=name,
                arguments=args,
            ),
            message(n + 2, "user", result(call, doc)),
        ]
    return events, docs


def observations(events: list[Event], turn: str) -> list[str]:
    return [
        b["content"]
        for msg in build(events, turn).messages
        for b in msg["content"]
        if b["type"] == "tool_result"
    ]


def score(values: Sequence[str]) -> dict[str, int]:
    return {
        "chars_with_markers": sum(map(len, values)),
        "cities": sum(city in values[i] for i, city in enumerate(CITIES)),
        "file_tails": sum(f"file-{i}" in values[3 + i] for i in range(5)),
    }


def compare() -> dict[str, object]:
    events, docs = fixture()
    first = observations(events, "a")
    follow = events + [
        message(41, "assistant", text("Here are the three jobs.")),
        event(42, "turn.succeeded"),
        message(43, "user", text("Recheck the first office."), turn="b"),
    ]
    second = observations(follow, "b")
    # A legal sliding window retains complete tool exchanges within the same
    # payload allowance. Count observations only, not their envelopes.
    start = 0
    while sum(map(len, docs[start:])) > 32768:
        start += 1
    return {
        "all": score(docs),
        "window": score([""] * start + docs[start:]),
        "mask_last_two": score(["[omitted]"] * 6 + docs[-2:]),
        "extract_first_256": score([d[:256] for d in docs]),
        "dqx": score(second),
        "first": score(first),
        "followup_lengths": list(map(len, second)),
        "stable": first == second,
    }


if __name__ == "__main__":
    print(json.dumps(compare(), indent=2))
