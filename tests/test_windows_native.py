"""The Windows operations take no command, path or file name from dqx."""

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from computer.mac import windows
from computer.mac.windows import LIMIT, decoded, native_tools, selected_text, target


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"app": "cmd"},
        {"app": "powershell.exe"},
        {"app": "Notepad", "url": "https://example.org"},
        {"app": "Notepad", "path": "C:\\secret.txt"},
        {"app": "Browser"},
        {"app": "Browser", "url": "http://example.org"},
        {"app": "Browser", "url": "file:///C:/Windows/System32/calc.exe"},
        {"app": "Browser", "url": "https://user@example.org"},
        {"app": "Browser", "url": "https://example.org/a b"},
        {"app": "Browser", "url": 'https://example.org/"&calc'},
        {"app": "Browser", "url": "https:///x"},
        {"app": "Browser", "url": "https://example.org/\x00"},
        {"app": "Browser", "url": ["https://example.org"]},
    ],
)
async def test_nothing_but_the_listed_programs_and_https(
    args: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(windows, "_open", opened.append)
    with pytest.raises(ValueError):
        target(args)
    assert (await native_tools()["pc_open"].run(args))["is_error"]
    assert opened == []


async def test_a_listed_program_opens_from_windows_own_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(windows, "_open", opened.append)
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    tool = native_tools()["pc_open"]
    assert not (await tool.run({"app": "Notepad"}))["is_error"]
    url = "https://example.org/a?b=1&c=%E4%BD%A0"
    assert not (await tool.run({"app": "Browser", "url": url}))["is_error"]
    assert opened == [str(Path("C:\\Windows") / "System32" / "notepad.exe"), url]


async def test_only_the_owner_picks_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = []

    async def choose() -> str:
        asked.append(1)
        return "内容"

    monkeypatch.setattr(windows, "_choose", choose)
    tool = native_tools()["pc_choose_text"]
    assert (await tool.run({"path": str(tmp_path)}))["is_error"] and not asked
    assert await tool.run({}) == {"content": "内容", "is_error": False}


def test_a_picked_file_is_short_text_and_no_link(tmp_path: Path) -> None:
    path = tmp_path / "报告.txt"
    for data in (
        "你好".encode(),
        "你好".encode("utf-8-sig"),
        "你好".encode("gb18030"),
        "你好".encode("utf-16"),
    ):
        path.write_bytes(data)
        assert selected_text(path) == "你好"
    path.write_bytes(b"x" * LIMIT)
    assert len(selected_text(path)) == LIMIT
    for bad in (b"x" * (LIMIT + 1), b"MZ\0\0"):
        path.write_bytes(bad)
        with pytest.raises(ValueError):
            selected_text(path)
    with pytest.raises(ValueError):
        selected_text(tmp_path)
    with pytest.raises(OSError):
        selected_text(tmp_path / "missing.txt")


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows'")
def test_a_junction_is_refused(tmp_path: Path) -> None:
    assert sys.platform == "win32"
    import _winapi

    _winapi.CreateJunction(str(tmp_path), str(tmp_path / "link"))
    try:
        with pytest.raises(ValueError):
            selected_text(tmp_path / "link")
    finally:
        os.rmdir(tmp_path / "link")


def test_every_call_asks_and_outside_content_blocks_it() -> None:
    for name, tool in native_tools().items():
        rule = tool.definition["rule"]
        assert name.startswith("pc_") and tool.definition["replay"] == "never"
        assert (rule["clean"], rule["tainted"]) == ("ask", "deny")
    assert native_tools()["pc_choose_text"].definition["rule"]["reads_external"]
    with pytest.raises(ValueError):
        decoded(b"a\0b")
