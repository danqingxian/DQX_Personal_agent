"""The six changes to the loop, as edits to each engine's source.

`PLAIN` is the new loop as written for new tasks only. `CAREFUL` starts again from
the old loop and follows the engine's documentation for tasks in flight. Where the
documentation asks for nothing, there is no careful edit and the plain one is used.
"""

import difflib
from pathlib import Path

type Edits = list[tuple[str, str]]

CHANGES = ("none", "add", "remove", "reorder", "arguments", "rename", "split")
NEW_TOOL: Edits = [("TOOL = world.write_v1\n", "TOOL = world.write_v2\n")]

# The same adapter for every engine: a saved call may still have the old arguments.
ADAPTER = """TOOL = world.write_v2


def current(arguments: dict[str, Any]) -> dict[str, Any]:
    if "path" in arguments:
        return {
            "file": arguments["path"],
            "text": arguments["text"],
            "mode": "create",
        }
    return arguments
"""

_DQX_STEPS = """                await once(run, "check", call)
                await once(run, "announce", call)
"""
_DBOS_CHECK = """@DBOS.step()
async def check(arguments: dict[str, Any]) -> None:
    await world.step("check", arguments)
"""
_DBOS_STEPS = """        await check(arguments)
        await announce(arguments)
"""
_GRAPH_CHECK = """async def check(state: State) -> None:
    await world.step("check", state["reply"]["call"]["arguments"])
"""
_GRAPH_ROUTE = 'return "check" if state["reply"]["call"] else END'
_GRAPH_NODE = '    builder.add_node("check", check)\n'
_GRAPH_EDGE = '    builder.add_edge("check", "announce")\n'
_GRAPH_AFTER = '    builder.add_conditional_edges("announce", after_announce)\n'


def _dbos_step(name: str) -> str:
    return _DBOS_CHECK.replace("check", name)


def _graph_step(name: str) -> str:
    return _GRAPH_CHECK.replace("check", name)


PLAIN: dict[str, dict[str, Edits]] = {
    "dqx": {
        "none": [],
        "add": [
            (_DQX_STEPS, '                await once(run, "scan", call)\n' + _DQX_STEPS)
        ],
        "remove": [('                await once(run, "check", call)\n', "")],
        "reorder": [
            (
                _DQX_STEPS,
                """                await once(run, "announce", call)
                await once(run, "check", call)
""",
            )
        ],
        "arguments": NEW_TOOL,
        "rename": [('once(run, "check", call)', 'once(run, "vet", call)')],
        "split": [
            (
                _DQX_STEPS,
                """                await once(run, "classify", call)
                await once(run, "decide", call)
                await once(run, "announce", call)
""",
            )
        ],
    },
    "dbos": {
        "none": [],
        "add": [
            (_DBOS_CHECK, _dbos_step("scan") + "\n\n" + _DBOS_CHECK),
            (_DBOS_STEPS, "        await scan(arguments)\n" + _DBOS_STEPS),
        ],
        "remove": [
            (_DBOS_CHECK + "\n\n", ""),
            ("        await check(arguments)\n", ""),
        ],
        "reorder": [
            (
                _DBOS_STEPS,
                "        await announce(arguments)\n        await check(arguments)\n",
            )
        ],
        "arguments": NEW_TOOL,
        "rename": [
            (_DBOS_CHECK, _dbos_step("vet")),
            ("await check(arguments)", "await vet(arguments)"),
        ],
        "split": [
            (_DBOS_CHECK, _dbos_step("classify") + "\n\n" + _dbos_step("decide")),
            (
                "        await check(arguments)\n",
                "        await classify(arguments)\n        await decide(arguments)\n",
            ),
        ],
    },
    "graph": {
        "none": [],
        "add": [
            (_GRAPH_CHECK, _graph_step("scan") + "\n\n" + _GRAPH_CHECK),
            (_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "scan")),
            (_GRAPH_NODE, '    builder.add_node("scan", scan)\n' + _GRAPH_NODE),
            (_GRAPH_EDGE, '    builder.add_edge("scan", "check")\n' + _GRAPH_EDGE),
        ],
        "remove": [
            (_GRAPH_CHECK + "\n\n", ""),
            (_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "announce")),
            (_GRAPH_NODE, ""),
            (_GRAPH_EDGE, ""),
        ],
        "reorder": [
            (_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "announce")),
            (_GRAPH_EDGE, '    builder.add_edge("announce", "check")\n'),
            (_GRAPH_AFTER, _GRAPH_AFTER.replace('"announce"', '"check"')),
        ],
        "arguments": NEW_TOOL,
        "rename": [
            (_GRAPH_CHECK, _graph_step("vet")),
            (_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "vet")),
            (_GRAPH_NODE, '    builder.add_node("vet", vet)\n'),
            (_GRAPH_EDGE, '    builder.add_edge("vet", "announce")\n'),
        ],
        "split": [
            (_GRAPH_CHECK, _graph_step("classify") + "\n\n" + _graph_step("decide")),
            (_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "classify")),
            (
                _GRAPH_NODE,
                """    builder.add_node("classify", classify)
    builder.add_node("decide", decide)
""",
            ),
            (
                _GRAPH_EDGE,
                """    builder.add_edge("classify", "decide")
    builder.add_edge("decide", "announce")
""",
            ),
        ],
    },
}

CAREFUL: dict[str, dict[str, Edits]] = {
    # Records are plain events, so the loop accepts the old name of a finished step.
    "dqx": {
        "arguments": [
            (NEW_TOOL[0][0], ADAPTER),
            ("use(TOOL, call.arguments)", "use(TOOL, current(call.arguments))"),
        ],
        "rename": [
            (
                '                await once(run, "check", call)\n',
                """                if not recorded(run, "check", call):
                    await once(run, "vet", call)
""",
            )
        ],
        "split": [
            (
                '                await once(run, "check", call)\n',
                """                if not recorded(run, "check", call):
                    await once(run, "classify", call)
                    await once(run, "decide", call)
""",
            )
        ],
    },
    # Upgrading Workflow Code, "Patching": keep the old path behind DBOS.patch().
    # A step's `name` parameter keeps the recorded name of a renamed function.
    "dbos": {
        "add": [
            (_DBOS_CHECK, _dbos_step("scan") + "\n\n" + _DBOS_CHECK),
            (
                _DBOS_STEPS,
                """        if await DBOS.patch_async("scan"):
            await scan(arguments)
"""
                + _DBOS_STEPS,
            ),
        ],
        "remove": [
            (
                "        await check(arguments)\n",
                """        if not await DBOS.patch_async("no-check"):
            await check(arguments)
""",
            )
        ],
        "reorder": [
            (
                _DBOS_STEPS,
                """        if await DBOS.patch_async("announce-first"):
            await announce(arguments)
            await check(arguments)
        else:
            await check(arguments)
            await announce(arguments)
""",
            )
        ],
        "arguments": [
            (NEW_TOOL[0][0], ADAPTER),
            ("use(TOOL, arguments)", "use(TOOL, current(arguments))"),
        ],
        "rename": [
            (_DBOS_CHECK, _dbos_step("vet").replace("step()", 'step(name="check")')),
            ("await check(arguments)", "await vet(arguments)"),
        ],
        "split": [
            (
                _DBOS_CHECK,
                "\n\n".join(
                    [_DBOS_CHECK, _dbos_step("classify"), _dbos_step("decide")]
                ),
            ),
            (
                "        await check(arguments)\n",
                """        if await DBOS.patch_async("two-checks"):
            await classify(arguments)
            await decide(arguments)
        else:
            await check(arguments)
""",
            ),
        ],
    },
    # Backward compatibility: removals and renames keep the old node until threads
    # drain; a change of meaning branches on a version stamped at thread start.
    "graph": {
        "remove": [(_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "announce"))],
        "reorder": [
            (
                "    task: str\n",
                "    task: str\n    flow_version: NotRequired[int]\n",
            ),
            ("Any, TypedDict", "Any, NotRequired, TypedDict"),
            (
                '    return {"task": task, "results": []}',
                '    return {"task": task, "results": [], "flow_version": 2}',
            ),
            (
                """def after_model(state: State) -> str:
    return "check" if state["reply"]["call"] else END


def after_announce(state: State) -> str:
""",
                """def announce_first(state: State) -> bool:
    return state.get("flow_version", 1) >= 2


def after_model(state: State) -> str:
    if not state["reply"]["call"]:
        return END
    return "announce" if announce_first(state) else "check"


def after_check(state: State) -> str:
    return after_both(state) if announce_first(state) else "announce"


def after_announce(state: State) -> str:
    return "check" if announce_first(state) else after_both(state)


def after_both(state: State) -> str:
""",
            ),
            (
                _GRAPH_EDGE,
                '    builder.add_conditional_edges("check", after_check)\n',
            ),
        ],
        "arguments": [
            (NEW_TOOL[0][0], ADAPTER),
            (
                'use(TOOL, state["reply"]["call"]["arguments"])',
                'use(TOOL, current(state["reply"]["call"]["arguments"]))',
            ),
        ],
        "rename": [
            (_GRAPH_CHECK, _graph_step("vet")),
            (_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "vet")),
            (
                _GRAPH_NODE,
                """    builder.add_node("vet", vet)
    builder.add_node("check", vet)
""",
            ),
            (
                _GRAPH_EDGE,
                '    builder.add_edge("vet", "announce")\n' + _GRAPH_EDGE,
            ),
        ],
        "split": [
            (
                _GRAPH_CHECK,
                "\n\n".join(
                    [_GRAPH_CHECK, _graph_step("classify"), _graph_step("decide")]
                ),
            ),
            (_GRAPH_ROUTE, _GRAPH_ROUTE.replace("check", "classify")),
            (
                _GRAPH_NODE,
                _GRAPH_NODE
                + """    builder.add_node("classify", classify)
    builder.add_node("decide", decide)
""",
            ),
            (
                _GRAPH_EDGE,
                _GRAPH_EDGE
                + """    builder.add_edge("classify", "decide")
    builder.add_edge("decide", "announce")
""",
            ),
        ],
    },
}


def source(engine: str, change: str, careful: bool) -> str:
    """The new release's loop, or the old one when the change is `none`."""
    text = (Path(__file__).parent / "loops" / f"{engine}.py").read_text()
    edits = PLAIN[engine][change]
    if careful:
        edits = CAREFUL[engine].get(change, edits)
    for old, new in edits:
        if text.count(old) != 1:
            raise ValueError(
                f"{engine} {change}: {old!r} occurs {text.count(old)} times"
            )
        text = text.replace(old, new)
    return text


def statements(text: str) -> list[str]:
    """Lines of code without indentation, blank lines and comments."""
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def compatibility_lines(engine: str, change: str) -> int:
    """Lines the careful version has and the plain one does not."""
    plain = statements(source(engine, change, careful=False))
    careful = statements(source(engine, change, careful=True))
    return sum(line.startswith("+ ") for line in difflib.ndiff(plain, careful))
