"""Local fixture data shared by independent stdio server processes."""

import json
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

Record = dict[str, Any]


def _lock(descriptor: int) -> None:
    """Wait for the lock and keep it until the file is closed."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        while True:
            try:
                return msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError:
                time.sleep(0.01)
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_EX)


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = path

    def read(self) -> Record:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        for key in ("inbox", "events"):
            for index, item in enumerate(data.get(key, [])):
                item.setdefault("id", f"{key}-{index}")
        return data

    @contextmanager
    def edit(self) -> Iterator[Record]:
        # Lock a stable inode: the data file itself is replaced on commit.
        with self.path.with_suffix(".lock").open("a") as lock:
            _lock(lock.fileno())
            data = self.read()
            yield data
            with NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.path.parent, delete_on_close=False
            ) as temp:
                json.dump(data, temp, ensure_ascii=False)
                temp.flush()
                os.fsync(temp.fileno())
                # Windows replaces only a closed file.
                temp.close()
                os.replace(temp.name, self.path)


def find(records: list[Record], key: str) -> Record:
    for item in records:
        if item["id"] == key:
            return item
    raise ToolError("Unknown id")
