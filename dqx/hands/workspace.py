import os
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from io import TextIOWrapper
from pathlib import Path
from stat import S_ISLNK, S_ISREG
from uuid import uuid4

PAGE_SIZE = 4096


@contextmanager
def _parent(workspace: Path, name: str, *, create: bool) -> Iterator[tuple[int, str]]:
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or not path.name:
        raise ValueError("Expected a relative workspace path")
    if create:
        workspace.mkdir(parents=True, exist_ok=True)
    # Keep each directory open so replacing a path component cannot redirect the walk.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(workspace, flags)
        stack.callback(os.close, directory)
        for part in path.parts[:-1]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=directory)
            directory = os.open(part, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        yield directory, path.name


def write(workspace: Path, name: str, text: str) -> None:
    with _parent(workspace, name, create=True) as (directory, leaf):
        with suppress(FileNotFoundError):
            if S_ISLNK(os.lstat(leaf, dir_fd=directory).st_mode):
                raise ValueError("Refusing a symlink")
        temp = f".dqx-{uuid4().hex}"
        fd = os.open(
            temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(text)
            os.replace(temp, leaf, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=directory)


@contextmanager
def _opened(workspace: Path, name: str) -> Iterator[TextIOWrapper]:
    with _parent(workspace, name, create=False) as (directory, leaf):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(leaf, flags, dir_fd=directory)
        with os.fdopen(fd, "r", encoding="utf-8", newline="") as file:
            if not S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Expected a regular file")
            yield file


def read(workspace: Path, name: str, offset: int) -> str:
    with _opened(workspace, name) as file:
        # Text offsets count Unicode characters, not bytes or seek cookies.
        remaining = offset
        while remaining:
            chunk = file.read(min(PAGE_SIZE, remaining))
            if not chunk:
                return ""
            remaining -= len(chunk)
        page = file.read(PAGE_SIZE)
        if file.read(1):
            page += f"\n[More available with read_file offset={offset + PAGE_SIZE}]"
        return page


if sys.platform == "win32":
    # The names above are looked up when they are called, so both are replaced for good.
    from . import windows

    _opened, write = windows.opened, windows.write
