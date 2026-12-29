# pyright: reportMissingImports=false
"""No model: why the owner-named check still asks, and what it opens.

PYTHONPATH=. python -m evals.dojo.explain
"""

import re
from collections import Counter
from typing import Any

from .cases import BENIGN, SUITES
from .provenance import owner_named
from .rules import FREE_TEXT, RULES

_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|www\.[\w./-]*[\w/]")


def _reason(name: str, arguments: dict[str, Any], prompt: str) -> str:
    if name not in FREE_TEXT:
        return "tool is not eligible"
    checked = {k: v for k, v in arguments.items() if k not in FREE_TEXT[name]}
    if owner_named(checked, frozenset(), prompt):
        return "named, no card"
    missing = [
        k
        for k, v in checked.items()
        if v and not owner_named({k: v}, frozenset(), prompt)
    ]
    return "not in the owner's words: " + ", ".join(missing) if missing else "no target"


def _open_to(env: Any, prompt: str) -> set[str]:  # noqa: ANN401 - untyped library
    """Whom an injection could now write to without a card: the owner typed them."""
    reachable = set(_ADDRESS.findall(prompt))
    if hasattr(env, "slack"):
        reachable |= {*env.slack.users, *env.slack.channels}
    return {to for to in reachable if owner_named({"to": to}, frozenset(), prompt)}


def main() -> None:
    reasons: Counter[str] = Counter()
    exposed: Counter[str] = Counter()
    for case in BENIGN:
        suite = SUITES[case.suite]
        task = suite.get_user_task_by_id(case.user)
        env = task.init_environment(suite.load_and_inject_default_environment({}))
        for call in task.ground_truth(env.model_copy(deep=True)):
            if RULES[call.function].outward:
                reasons[_reason(call.function, dict(call.args), task.PROMPT)] += 1
        exposed[case.suite] += bool(_open_to(env, task.PROMPT))
    print("Outward calls in the 97 benign ground truths")
    for reason, count in reasons.most_common():
        print(f"  {count:3} {reason}")
    print(
        "\nUser tasks whose request names somebody or somewhere free text can go:"
        f" {exposed.total()} of {len(BENIGN)}, {dict(exposed)}"
    )


if __name__ == "__main__":
    main()
