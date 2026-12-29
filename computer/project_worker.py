"""Worker sent to an ephemeral Linux container. Never unpack projects on the host."""

import json
import os
import select
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

ENV = {
    "HOME": "/tmp",
    "PATH": "/work/node_modules/.bin:/opt/nodejs/22/bin:/usr/local/bin:/usr/bin:/bin",
    "PYTHONPATH": "/work/.python",
    "LANG": "C.UTF-8",
}


class Bridge(socketserver.BaseRequestHandler):
    """Package managers speak HTTP proxy over TCP. Only the installer gets a socket."""

    def handle(self) -> None:
        with socket.socket(socket.AF_UNIX) as proxy:
            proxy.connect("/packages.sock")
            pair = [self.request, proxy]
            while ready := select.select(pair, [], [], 25)[0]:
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    (proxy if source is self.request else self.request).sendall(data)


def execute(argv: list[str], env: dict[str, str]) -> dict[str, Any]:
    with tempfile.TemporaryFile(dir="/tmp") as log:
        try:
            code = subprocess.run(
                argv,
                check=False,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=40,
            ).returncode
        except subprocess.TimeoutExpired:
            return {"ok": False, "output": "Package fetch timed out"}
        log.seek(max(0, log.tell() - 8192))
        return {
            "ok": code == 0,
            "output": f"exit {code}\n" + log.read(8192).decode(errors="replace"),
        }


def install(manager: str, packages: list[str]) -> dict[str, Any]:
    if manager == "npm":
        argv = [
            "npm",
            "install",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--no-update-notifier",
            "--fetch-retries=0",
            "--registry=https://registry.npmjs.org",
            "--prefix=/work",
        ]
    else:
        argv = [
            "/usr/bin/python3",
            "-I",
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            "--disable-pip-version-check",
            "--no-input",
            "--no-cache-dir",
            "--no-compile",
            "--index-url=https://pypi.org/simple",
            "--target=/work/.python",
        ]
    with socketserver.ThreadingTCPServer(("localhost", 0), Bridge) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            proxy = f"http://localhost:{server.server_address[1]}"
            return execute(
                argv + packages,
                ENV
                | {
                    "https_proxy": proxy,
                    "HTTPS_PROXY": proxy,
                    "PIP_CONFIG_FILE": os.devnull,
                },
            )
        finally:
            server.shutdown()


def file_action(action: dict[str, Any]) -> dict[str, Any]:
    path = Path(action["path"])
    if path.is_absolute() or not path.resolve().is_relative_to(Path.cwd()):
        raise ValueError
    if action["action"] == "write":
        path.parent.mkdir(parents=True, exist_ok=True)
        count = path.write_text(action["text"], encoding="utf-8")
        return {"ok": True, "output": f"Wrote {count} characters to {path}"}
    if (
        path.suffix.lower() != ".html"
        or not path.is_file()
        or path.stat().st_size > 512 * 1024
    ):
        raise ValueError
    return {"ok": True, "output": path.read_text(encoding="utf-8")}


def unpack(sizes: list[int], destination: Path) -> None:
    for size in sizes:
        subprocess.run(
            [
                "/usr/bin/tar",
                "xzf",
                "-",
                "--no-same-owner",
                "--no-same-permissions",
                "--no-overwrite-dir",
            ],
            cwd=destination,
            input=sys.stdin.buffer.read(size),
            check=True,
        )


def package_dir(manager: str) -> Path:
    return Path({"npm": "node_modules", "pip": ".python"}[manager])


def replace_packages(package: Path, sizes: list[int]) -> None:
    # Stage on the same volume so switching directories uses rename.
    temp = Path(tempfile.mkdtemp(dir="."))
    previous = None
    try:
        unpack(sizes, temp)
        staged = temp / package
        if not staged.is_dir() or staged.is_symlink():
            raise ValueError("Missing package directory")
        if package.is_symlink() or package.exists():
            previous = package.rename(temp / "previous")
        staged.rename(package)
        previous = None
    finally:
        # A concurrent build can block rollback. Keep the backup if that happens.
        if previous is not None:
            previous.rename(package)
        shutil.rmtree(temp)


def main() -> None:
    request = json.loads(sys.stdin.buffer.readline())
    action = request["action"]
    kind = action["action"]
    if kind == "install":
        result = install(action["manager"], action["packages"].split())
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if result["ok"]:
            subprocess.run(
                ["/usr/bin/tar", "czf", "-", package_dir(action["manager"])], check=True
            )
        return
    if kind == "replace":
        replace_packages(package_dir(action["manager"]), request["archives"])
        result = {"ok": True, "output": "Installed"}
    elif kind == "restore":
        unpack(request["archives"], Path.cwd())
        result = {"ok": True, "output": "Restored"}
    else:
        try:
            result = file_action(action)
        except (ValueError, OSError, RuntimeError):
            result = {
                "ok": False,
                "output": "Use a relative project path. Preview requires a standalone HTML file up to 512 KiB.",
            }
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
