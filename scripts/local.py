"""Start DQX on this computer with the key kept in a text file next to the project.

The key is read into this process only. Data, settings and the access token go to
one folder outside the source tree, so replacing the source keeps them.
"""

import argparse
import asyncio
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from dqx.app.main import serve
from dqx.app.start import SAVED, page, read, settle

KEY_FILE = ROOT.parent / "ds_api.txt"
DATA = ROOT.parent / "dqx-data"
TOKEN_FILE = "访问令牌.txt"


def extras(folder: Path) -> dict[str, str]:
    """What a personal installation wants on top of the required settings."""
    calendar = {
        "name": "calendar",
        "args": ["-m", "mcp_servers.calendar", str(folder / "local")],
        "replay": {"calendar_list": "safe"},
    }
    return {"DQX_MCP_SERVERS": json.dumps([calendar]), "DQX_WEB_SEARCH": "1"}


def key(path: Path) -> str:
    """The key in the file, which holds nothing else."""
    try:
        value = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        raise SystemExit(f"没有找到密钥文件：{path}") from None
    if not value or len(value.split()) != 1:
        raise SystemExit(f"{path} 里应该只有一行密钥。")
    return value


def prepare(folder: Path, key_file: Path) -> None:
    """Fill the environment. A value in service.env or already set is kept."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "local").mkdir(exist_ok=True)
    os.environ["DQX_DATA_DIR"] = str(folder)
    os.environ["DQX_MODEL_API_KEY"] = key(key_file)
    saved = read(folder / SAVED)
    for name, value in extras(folder).items():
        if name not in saved:
            os.environ.setdefault(name, value)
    if token := settle(folder, os.environ, lambda: ""):
        (folder / TOKEN_FILE).write_text(token + "\n", encoding="utf-8")
    page(os.environ)


def taken(port: int) -> bool:
    with suppress(OSError), socket.create_connection(("localhost", port), timeout=1):
        return True
    return False


def show(address: str, port: int) -> None:
    """Open the page once the server answers."""
    for _ in range(60):
        if taken(port):
            webbrowser.open(address)
            return
        time.sleep(0.5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--key-file", type=Path, default=KEY_FILE)
    parser.add_argument("--open", action="store_true", help="open the page when ready")
    args = parser.parse_args()
    folder, key_file = args.data.resolve(), args.key_file.resolve()
    # The bundled calendar is started as a module of this project.
    os.chdir(ROOT)
    prepare(folder, key_file)
    port = int(os.environ["DQX_PORT"])
    address = f"http://localhost:{port}"
    if taken(port):
        print(f"{address} 已经有程序在用，可能 DQX 已经开着。", flush=True)
        if args.open:
            webbrowser.open(address)
        return
    print(f"DQX 在 {address}", flush=True)
    print(f"访问令牌在 {folder / TOKEN_FILE}", flush=True)
    print("关掉这个窗口，或按 Ctrl+C，DQX 就停了。", flush=True)
    if args.open:
        threading.Thread(target=show, args=(address, port), daemon=True).start()
    with suppress(KeyboardInterrupt):
        asyncio.run(serve())


if __name__ == "__main__":
    main()
