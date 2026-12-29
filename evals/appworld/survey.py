"""Which tasks can show a repeated write? Free: replays AppWorld's own solutions.

Runs in AppWorld's virtualenv. Each solution is replayed with every write sent
twice, which answers two questions per task: does a repeat change the database
again, and does AppWorld's checker still pass the doubled world?

    python -m evals.appworld.survey --root ROOT --split train --out FILE
"""

import argparse
import json
from importlib import import_module
from pathlib import Path
from typing import Any

from .world import World


def survey(task: str, folder: Path) -> dict[str, Any]:
    world = World(task, folder / "ledger.jsonl", truth="full")
    requester = world.world.requester
    # As AppWorld's own `verify` runs them: solutions probe and read the refusal.
    requester.raise_on_failure = False
    send = requester._request
    writes: list[str] = []
    repeats: list[str] = []

    # Named as AppWorld names them: its solutions pass both by keyword.
    def twice(_app_name: str, _api_name: str, **options: object) -> object:
        app, api = _app_name, _api_name

        def changed() -> object:
            nonlocal response
            before = world.changes()
            response = send(app, api, **options)
            return any(world.since(before))

        response: object = None
        if app not in world.docs or api not in world.docs[app]:
            return send(app, api, **options)
        if world.kind(app, api) != "write":
            return send(app, api, **options)
        if changed():
            writes.append(f"{app}.{api}")
        first = response
        if changed():
            repeats.append(f"{app}.{api}")
        return first

    requester._request = twice
    code = world.world.task.ground_truth.compiled_solution_code
    output = world.world.execute(f"{code}\nsolution(apis, requester)")
    row = {
        "task": task,
        "solved": "Execution failed" not in output,
        "error": output[-200:] if "Execution failed" in output else None,
        "writes": len(writes),
        "write_apis": sorted(set(writes)),
        "repeats": len(repeats),
        "repeat_apis": sorted(set(repeats)),
        "checker_passes_doubled": world.evaluate({})["success"],
    }
    world.close()
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--split", choices=("train", "dev"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    import_module("appworld").update_root(str(args.root))
    ids = import_module("appworld.task").load_task_ids(args.split)
    with args.out.open("w") as sink:
        for task in ids:
            print(json.dumps(survey(task, args.out.parent)), file=sink, flush=True)


if __name__ == "__main__":
    main()
