from pathlib import Path

import pytest

from computer.mac.native import LIMIT, launch_args, native_tools, selected_text


async def test_mac_file_requires_local_choice(tmp_path: Path) -> None:
    choice = native_tools()["mac_choose_text"]
    assert (await choice.run({"path": str(tmp_path)}))["is_error"]
    path = tmp_path / "report.txt"
    path.write_text("hello")
    assert selected_text(path) == "hello"
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(OSError):
        selected_text(alias)
    path.write_bytes(b"x" * (LIMIT + 1))
    with pytest.raises(ValueError):
        selected_text(path)


def test_mac_does_not_accept_commands_or_local_urls() -> None:
    for options in [
        {"app": "Terminal"},
        {"app": "Safari", "url": "file:///tmp/a"},
        {"app": "Notes", "url": "https://example.org"},
    ]:
        with pytest.raises(ValueError):
            launch_args(options)
    assert (
        launch_args({"app": "Safari", "url": "https://example.org"})[-1]
        == "https://example.org"
    )
