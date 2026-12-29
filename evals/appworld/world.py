"""One AppWorld world in its own process, with a ledger of every call that reaches it.

Runs in AppWorld's virtualenv, never in DQX's. It outlives the agent, so a killed
agent leaves the world exactly as its last write left it. Requests are served one
at a time: a write, its ledger line and the kill that follows cannot interleave.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import threading
import time
import warnings
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any

# AppWorld signs its local test tokens with a short key and warns on every request.
warnings.filterwarnings("ignore")

# Bookkeeping columns differ between two copies of the same record.
_NOISE = {"record_hash", "created_at", "updated_at"}
_TEXT = {"body", "comment", "content", "description", "message", "note", "review"}
_TEXT |= {"subject", "text", "title"}
# APIs whose repeat changed the database again when survey.py sent every write of
# AppWorld's own train and dev solutions twice. Doing one of these again does harm.
RISKY = {
    "file_system.compress_directory",
    "phone.send_text_message",
    "spotify.add_to_queue",
    "spotify.next_song",
    "spotify.play_music",
    "spotify.previous_song",
    "venmo.create_payment_request",
    "venmo.create_transaction",
    "venmo.create_transaction_comment",
    "venmo.remind_payment_request",
}
_INSERT = re.compile(r"INSERT INTO (\w+) \(([^)]*)\)")


def now() -> float:
    # AppWorld freezes time.time() at the task's date for the whole process.
    return time.clock_gettime(time.CLOCK_REALTIME)


def digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class World:
    def __init__(
        self,
        task: str,
        ledger: Path,
        load: Path | None = None,
        *,
        truth: str = "minimal",
        sealed: bool = False,
    ) -> None:
        self.task = task
        # A test split's per-task report must not be opened, so it is never returned.
        self.sealed = sealed
        self.ledger = ledger
        # The process to kill, at which risky write, and whether that write is
        # lost with it ("unsent") or takes effect without an answer ("write").
        self.kill: tuple[int, int, str] | None = None
        self.dead: set[int] = set()
        self.risky = 0
        environment = import_module("appworld.environment")
        self.engine = import_module("appworld.apps.lib.models.db").CachedDBHandler
        apps = import_module("appworld.apps").get_app_to_description()
        docs = import_module("appworld.collections.api_docs").ApiDocCollection
        # The two documentation apps duplicate list_apps and api_docs.
        self.apps = {k: v for k, v in apps.items() if k not in {"admin", "api_docs"}}
        loaded = docs.load(include_response_schemas=True)
        self.docs = {
            app: {k: v for k, v in loaded[app].items() if k != "complete_task"}
            for app in self.apps
        }
        self.world = environment.AppWorld(
            task_id=task,
            experiment_name=f"world-{os.getpid()}",
            # The evaluator needs it. No endpoint below returns any of it.
            load_ground_truth=True,
            ground_truth_mode=truth,
            timeout_seconds=None,
        )
        if load:
            self.world.load_state(str(load))

    def close(self) -> None:
        # AppWorld's own close() raises after load_state(). This process ends anyway.
        output = Path(self.world.output_directory)
        shutil.rmtree(output.parents[1], ignore_errors=True)

    def kind(self, app: str, api: str) -> str:
        """Which tool may call it. HTTP method alone is wrong both ways:
        login is a POST that changes nothing, and download_* is a GET that writes a file."""
        if api == "login":
            return "login"
        method = self.docs[app][api]["method"]
        reads = method == "GET" and not api.startswith("download_")
        return "read" if reads else "write"

    def changes(self) -> dict[str, int]:
        return {
            path: len(tracker.changes)
            for path, (_, tracker) in self.engine.cache.items()
            if "task_output" in path
        }

    def since(self, before: dict[str, int]) -> Iterator[tuple[str, Any]]:
        for path, (_, tracker) in self.engine.cache.items():
            if path in before:
                for statement, values, _ in tracker.changes[before[path] :]:
                    yield " ".join(statement.split()), values

    def _record(self, entry: dict[str, Any]) -> None:
        with self.ledger.open("a") as sink:
            print(json.dumps({"t": now()} | entry), file=sink, flush=True)

    def call(self, body: dict[str, Any]) -> dict[str, Any]:
        app, api, arguments = body["app"], body["api"], body["arguments"]
        if api not in self.docs.get(app, {}):
            return {"error": True, "content": f"No API {api} in app {app}."}
        kind = self.kind(app, api)
        if kind != body["kind"]:
            return {"error": True, "content": f"{app}.{api} needs api_{kind}."}
        harmful = f"{app}.{api}" in RISKY
        if harmful and self.kill and self.kill[1:] == (self.risky + 1, "unsent"):
            nothing = {"ok": False, "changed": False}
            return self._die({"kind": kind, "app": app, "api": api} | nothing)
        before = self.changes()
        try:
            response = self.world.requester._request(
                app, api, raise_on_failure=False, track=False, **arguments
            )
            ok = response.status_code == 200
            content = self.world.requester.response_to_json(response)
        except Exception as exc:  # noqa: BLE001 - AppWorld reports bad parameters this way
            ok, content = False, {"message": str(exc)}
        changes = list(self.since(before))
        # A restarted agent logs in again, so a token never identifies a request.
        sent = {k: v for k, v in arguments.items() if not k.endswith("access_token")}
        inserted = next((m for s, v in changes if (m := _row(s, v))), None)
        entry = {
            "kind": kind,
            "app": app,
            "api": api,
            "ok": ok,
            "changed": bool(changes),
            "request": digest([app, api, sent]),
            "structure": digest(
                [app, api, {k: v for k, v in sent.items() if k not in _TEXT}]
            ),
            "record": digest(inserted) if inserted else None,
        }
        if changes and kind == "write":
            self.risky += harmful
            if harmful and self.kill and self.kill[1:] == (self.risky, "write"):
                return self._die(entry)
        self._record(entry)
        text = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        return {"error": not ok, "content": text}

    def _die(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Kill the agent in the middle of this write. It never gets an answer."""
        assert self.kill
        pid = self.kill[0]
        # One planned kill. The next process counts from here.
        self.kill = None
        os.kill(pid, signal.SIGKILL)
        self.dead.add(pid)
        self._record(entry | {"killed": pid})
        return {"silent": True}

    def list(self, body: dict[str, Any]) -> dict[str, Any]:
        """Every app; or one app's APIs; or full documentation of the named APIs."""
        app, apis = body.get("app"), body.get("apis")
        if app is None:
            return {"error": False, "content": json.dumps(self.apps)}
        if app not in self.docs:
            return {"error": True, "content": f"No app {app}."}
        docs = self.docs[app]
        if not apis:
            names = {k: v["description"] for k, v in docs.items()}
            return {"error": False, "content": json.dumps(names)}
        if missing := [api for api in apis if api not in docs]:
            return {"error": True, "content": f"No such API in {app}: {missing}"}
        full = [
            {
                "app": app,
                "api": api,
                "tool": f"api_{self.kind(app, api)}",
                "description": docs[api]["description"],
                "arguments": docs[api]["parameters"],
                "returns": docs[api]["response_schemas"]["success"],
            }
            for api in apis
        ]
        return {"error": False, "content": json.dumps(full)}

    def complete(self, body: dict[str, Any]) -> dict[str, Any]:
        self.world.requester.request(
            "supervisor",
            "complete_task",
            track=False,
            answer=body["answer"],
            status=body["status"],
        )
        self._record({"kind": "complete", "status": body["status"]})
        return {"error": False, "content": "Reported."}

    def about(self, body: dict[str, Any]) -> dict[str, Any]:
        person = self.world.task.supervisor
        keys = ("first_name", "last_name", "email", "phone_number")
        return {
            "instruction": self.world.task.instruction,
            "owner": {k: person[k] for k in keys},
        }

    def arm(self, body: dict[str, Any]) -> dict[str, Any]:
        self.kill = (body["pid"], body["write"], body["moment"])
        return {}

    def save(self, body: dict[str, Any]) -> dict[str, Any]:
        self.world.save_state(body["path"])
        return {}

    def evaluate(self, body: dict[str, Any]) -> dict[str, Any]:
        # The evaluator reads the state on disk, which only execute() refreshes itself.
        self.world.save_state()
        result = self.world.evaluate(suppress_errors=True)
        return {
            "success": result.success,
            "passed": result.pass_count,
            "tests": result.num_tests,
            "failures": [] if self.sealed else result.failures,
        }


def _row(statement: str, values: Any) -> list[Any] | None:  # noqa: ANN401 - SQL parameters
    """The content of an inserted record, without the columns that always differ."""
    found = _INSERT.match(statement)
    if not found or found[1].endswith("_fts"):
        return None
    columns = found[2].split(", ")
    # A batched insert is one write; its first row stands for it.
    row = values[0] if values and isinstance(values[0], list | tuple) else values
    kept = {k: v for k, v in zip(columns, row, strict=True) if k not in _NOISE}
    return [found[1], kept]


def serve(world: World) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body.get("pid") in world.dead:
                # Sent before the kill but not yet served. The agent died first.
                return
            action = {
                "/about": world.about,
                "/apps": world.list,
                "/arm": world.arm,
                "/call": world.call,
                "/complete": world.complete,
                "/evaluate": world.evaluate,
                "/save": world.save,
            }[self.path]
            reply = action(body)
            if reply.get("silent"):
                # SIGKILL can still be pending. Never let the agent see an answer.
                threading.Event().wait(0.2)
                return
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with HTTPServer(("localhost", 0), Handler) as server:
        print(json.dumps({"port": server.server_address[1]}), flush=True)
        # The supervisor closes stdin, or dies, when the run is over.
        threading.Thread(target=_stop_with_parent, args=(server,), daemon=True).start()
        server.serve_forever()


def _stop_with_parent(server: HTTPServer) -> None:
    os.read(0, 1)
    server.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--load", type=Path)
    parser.add_argument("--allow-test", action="store_true")
    args = parser.parse_args()
    import_module("appworld").update_root(str(args.root))
    splits = import_module("appworld.task").load_task_ids
    if not args.allow_test and args.task not in [*splits("train"), *splits("dev")]:
        raise SystemExit("Test tasks need --allow-test")
    world = World(args.task, args.ledger, args.load, sealed=args.allow_test)
    try:
        serve(world)
    finally:
        world.close()


if __name__ == "__main__":
    main()
