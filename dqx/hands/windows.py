"""The workspace on Windows, with the same promise as the POSIX walk.

Windows has no openat. Holding each directory open without sharing deletion stops
anyone from renaming or replacing it, so a path checked once keeps its meaning until
the walk ends. A junction or symlink is opened as itself and refused.
"""

import ctypes
import os
import re
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from io import TextIOWrapper
from pathlib import Path, PureWindowsPath
from uuid import uuid4

assert sys.platform == "win32"

import msvcrt
from ctypes import wintypes


class _Information(ctypes.Structure):
    """BY_HANDLE_FILE_INFORMATION. Only the attributes are read."""

    _fields_ = (("attributes", wintypes.DWORD), ("rest", wintypes.DWORD * 12))


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.CreateFileW.restype = wintypes.HANDLE
_kernel.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
_kernel.GetFileInformationByHandle.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(_Information),
]
_kernel.GetFileType.argtypes = [wintypes.HANDLE]
_kernel.CloseHandle.argtypes = [wintypes.HANDLE]

_GENERIC_READ = 0x80000000
_READ_ATTRIBUTES = 0x80
_SHARE_READ_WRITE = 0x1 | 0x2
_OPEN_EXISTING = 3
_FLAGS = 0x02000000 | 0x00200000  # directories too, and a link as itself
_DIRECTORY = 0x10
_REPARSE = 0x400
_DISK = 1

# A colon names a drive or a hidden stream. Windows drops a final dot or space, and
# gives device names a meaning in every folder.
_REFUSED = re.compile(
    r'[<>:"|?*\x00-\x1f]|[. ]$|^(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])\s*(?:\.|$)',
    re.IGNORECASE,
)


def _open(path: Path, access: int, *, directory: bool) -> int:
    handle = _kernel.CreateFileW(
        str(path), access, _SHARE_READ_WRITE, None, _OPEN_EXISTING, _FLAGS, None
    )
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    info = _Information()
    if not _kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        error = ctypes.WinError(ctypes.get_last_error())
        _kernel.CloseHandle(handle)
        raise error
    kind = info.attributes
    if (
        kind & _REPARSE
        or bool(kind & _DIRECTORY) != directory
        or _kernel.GetFileType(handle) != _DISK
    ):
        _kernel.CloseHandle(handle)
        raise ValueError(
            "Expected a directory" if directory else "Expected a regular file"
        )
    return handle


@contextmanager
def parent(workspace: Path, name: str, *, create: bool) -> Iterator[Path]:
    """The checked path of the file, while no directory on the way can change."""
    path = PureWindowsPath(name)
    if (
        path.drive
        or path.root
        or not path.name
        or any(part == ".." or _REFUSED.search(part) for part in path.parts)
    ):
        raise ValueError("Expected a relative workspace path")
    if create:
        workspace.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        here = workspace
        stack.callback(
            _kernel.CloseHandle, _open(here, _READ_ATTRIBUTES, directory=True)
        )
        for part in path.parts[:-1]:
            here /= part
            if create:
                with suppress(FileExistsError):
                    here.mkdir()
            stack.callback(
                _kernel.CloseHandle, _open(here, _READ_ATTRIBUTES, directory=True)
            )
        yield here / path.name


def write(workspace: Path, name: str, text: str) -> None:
    with parent(workspace, name, create=True) as leaf:
        with suppress(FileNotFoundError):
            if os.lstat(leaf).st_file_attributes & _REPARSE:
                raise ValueError("Refusing a symlink")
        temp = leaf.with_name(f".dqx-{uuid4().hex}")
        try:
            with open(temp, "x", encoding="utf-8", newline="\n") as file:
                file.write(text)
            os.replace(temp, leaf)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def opened(workspace: Path, name: str) -> Iterator[TextIOWrapper]:
    with parent(workspace, name, create=False) as leaf:
        handle = _open(leaf, _GENERIC_READ, directory=False)
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        with os.fdopen(descriptor, "r", encoding="utf-8", newline="") as file:
            yield file
