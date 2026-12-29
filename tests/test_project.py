import asyncio
import json
import socket
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from computer import containers, gateway, network, project_worker, projects, workloads


def test_preview_cannot_escape_its_sandbox_or_touch_other_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dqx.hands.cloud import preview

    monkeypatch.chdir(tmp_path)
    (tmp_path / "link").symlink_to(tmp_path.parent)
    with pytest.raises(ValueError):
        project_worker.file_action(
            {"action": "write", "path": "link/user.txt", "text": "no"}
        )
    text = '"><script>parent.document.write(1)</script>'
    file = {"action": "write", "path": "app/index.html", "text": text}
    project_worker.file_action(file)
    wrapper = preview(
        project_worker.file_action(file | {"action": "preview"})["output"]
    )
    assert text not in wrapper and 'sandbox="allow-scripts"' in wrapper
    assert "default-src 'none'" in wrapper and "form-action 'none'" in wrapper


def test_failed_package_switch_keeps_both_the_backup_and_concurrent_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    package = Path("node_modules")
    package.mkdir()
    (package / "original").write_text("previous version")

    def stage(sizes: list[int], destination: Path) -> None:
        (destination / package).mkdir()

    rename = Path.rename

    def race(source: Path, target: Path) -> Path:
        result = rename(source, target)
        if source == package:
            # A running build recreates the directory before the install commits.
            package.mkdir()
            (package / "build").write_text("in progress")
        return result

    monkeypatch.setattr(project_worker, "unpack", stage)
    monkeypatch.setattr(Path, "rename", race)
    with pytest.raises(OSError):
        project_worker.replace_packages(package, [])
    assert (package / "build").read_text() == "in progress"
    assert [p.read_text() for p in tmp_path.rglob("original")] == ["previous version"]


async def test_installer_rejects_commands_options_and_other_registries() -> None:
    for spec in [
        "pkg@1.0.0 --script-shell=sh",
        "git+https://example.org",
        "file:.",
        "--global",
        "a@1.2.3;echo",
    ]:
        result = await projects.execute(
            "demo", {"action": "install", "manager": "npm", "packages": spec}
        )
        assert not result["ok"]
    async with await asyncio.start_server(
        network.registry, "localhost", 0, family=socket.AF_INET
    ) as server:
        r, w = await asyncio.open_connection(*server.sockets[0].getsockname())
        w.write(b"CONNECT registry.npmjs.org.example.org:443 HTTP/1.1\r\n\r\n")
        assert (await r.read()).startswith(b"HTTP/1.1 403")
        w.close()


async def test_persistent_project_survives_reopen_and_rejects_overwrite_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(projects, "DISK", tmp_path)
    monkeypatch.setattr(Path, "is_mount", lambda _: True)
    monkeypatch.setattr(projects.os, "chown", Mock())
    monkeypatch.setattr(workloads, "states", AsyncMock(return_value={}))
    assert (await projects.execute("demo", {"action": "create"}))["ok"]
    original = tmp_path / "demo" / "index.html"
    original.write_text("original game")
    for name in ["demo", "../demo", "a/b", "-bad", "demo,readonly"]:
        assert not (await projects.execute(name, {"action": "create"}))["ok"]
    assert not (await projects.execute("unknown", {"action": "run", "command": "pwd"}))[
        "ok"
    ]
    assert "demo" in (await projects.execute("list", {"action": "projects"}))["output"]
    assert original.read_text() == "original game"
    monkeypatch.setattr(Path, "is_mount", lambda _: False)
    assert not (await projects.execute("other", {"action": "create"}))["ok"]
    assert not (tmp_path / "other").exists()


async def test_background_build_and_service_have_independent_lifetimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(projects, "DISK", tmp_path)
    (tmp_path / "demo").mkdir()
    monkeypatch.setattr(Path, "is_mount", lambda _: True)
    active: dict[str, str] = {}
    launches = []

    async def docker(*args: str) -> str:
        if args[0] == "run":
            active[args[args.index("--name") + 1]] = "running"
            launches.append(args)
        elif args[0] == "stop":
            active[args[-1]] = "exited"
        elif args[0] == "inspect":
            return "0"
        else:
            raise AssertionError(args)
        return ""

    monkeypatch.setattr(containers, "image", AsyncMock(return_value="image"))
    monkeypatch.setattr(workloads, "states", AsyncMock(return_value=active))
    monkeypatch.setattr(containers, "docker", docker)
    monkeypatch.setattr(workloads, "logs", AsyncMock(return_value="ready"))
    monkeypatch.setattr(workloads.asyncio, "sleep", AsyncMock())
    assert (
        await projects.execute("demo", {"action": "serve", "command": "node server.js"})
    )["ok"]
    build = {"action": "run", "command": "npm test"}
    assert "background" in (await projects.execute("demo", build))["output"]
    assert not (await projects.execute("demo", build))["ok"]
    server, job = launches
    assert (
        "unless-stopped" in server
        and "none" in server
        and "container:dqx-app-demo" in job
    )
    assert "unless-stopped" not in job
    for process in launches:
        assert "--publish" not in process
        assert f"type=bind,src={tmp_path}/demo,dst=/work" in process
    assert (await projects.execute("demo", {"action": "cancel_job"}))["ok"]
    assert active == {"dqx-app-demo": "running", "dqx-job-demo": "exited"}
    assert "exit 0" in (await projects.execute("demo", {"action": "job"}))["output"]
    assert (await projects.execute("demo", {"action": "open_app"}))["ok"]
    assert (await projects.execute("demo", {"action": "stop"}))["ok"]
    assert not (await projects.execute("demo", {"action": "open_app"}))["ok"]


async def test_gateway_is_same_origin_and_forwards_no_browser_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forward = AsyncMock(return_value=(200, "application/json", b"[]"))
    monkeypatch.setattr(gateway, "forward", forward)

    async def post(host: str, origin: str) -> int:
        reader = asyncio.StreamReader()
        reader.feed_data(
            (
                f"POST /scores HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\n"
                "Content-Type: application/json\r\nCookie: private\r\nAuthorization: private\r\n"
                "Content-Length: 2\r\n\r\n{}"
            ).encode()
        )
        reader.feed_eof()
        return (await gateway.request(reader))[0]

    host = "demo.localhost:18443"
    assert await post(host, "http://other.localhost:18443") == 403
    assert await post(host, "null") == 403
    assert await post("host.example", "http://host.example") == 403
    forward.assert_not_awaited()
    assert await post(host, "http://" + host) == 200
    assert forward.await_args is not None
    key, payload = forward.await_args.args
    meta, body = payload.split(b"\n", 1)
    assert key == "demo" and body == b"{}"
    assert json.loads(meta) == ["POST", "/scores", "application/json"]


async def test_worker_round_trip_on_the_project_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    # Run the actual isolated Python worker locally, substituting only the
    # Docker launch and a disposable directory for its /work volume.
    folder = tmp_path / "demo"
    folder.mkdir()
    spawn = asyncio.create_subprocess_exec

    async def local(
        *args: str, stdin: int, stdout: int, stderr: int, limit: int
    ) -> asyncio.subprocess.Process:
        assert f"type=bind,src={folder},dst=/work" in args
        return await spawn(
            sys.executable,
            *args[args.index("-I") :],
            cwd=folder,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            limit=limit,
        )

    monkeypatch.setattr(projects, "DISK", tmp_path)
    monkeypatch.setattr(Path, "is_mount", lambda _: True)
    monkeypatch.setattr(containers, "image", AsyncMock(return_value="test"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", local)

    page = "<b>第二天继续</b>\n"
    assert (
        await projects.execute(
            "demo", {"action": "write", "path": "src/index.html", "text": page}
        )
    )["ok"]
    assert await projects.execute(
        "demo", {"action": "preview", "path": "src/index.html"}
    ) == {"ok": True, "output": page}
    assert not (await projects.execute("demo", {"action": "restore"}))["ok"]
    assert not (
        await projects.execute("demo", {"action": "replace", "manager": "npm"})
    )["ok"]


async def test_import_keeps_source_archives_and_never_overwrites_a_named_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deploy.cloud.import_project import restore

    archived = tmp_path / ".projects"
    archived.mkdir()
    turn = "a" * 32
    source = archived / f"{turn}.src.tgz"
    source.write_bytes(b"source")
    (archived / f"{turn}.pip.tgz").write_bytes(b"packages")
    monkeypatch.setattr(containers, "ROOT", tmp_path)
    monkeypatch.setattr(projects, "DISK", tmp_path)
    monkeypatch.setattr(Path, "is_mount", lambda _: True)
    monkeypatch.setattr(projects.os, "chown", Mock())
    worker = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(projects, "in_project", worker)

    await restore(turn, "demo")
    (tmp_path / "demo" / "work").write_text("updated")
    with pytest.raises(FileExistsError):
        await restore(turn, "demo")
    worker.assert_awaited_once_with(
        "demo", {"action": "restore"}, [b"source", b"packages"]
    )
    assert source.read_bytes() == b"source"
    assert (tmp_path / "demo" / "work").read_text() == "updated"
