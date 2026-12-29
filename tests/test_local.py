"""The launcher that keeps the key in a file next to the project."""

import hashlib
import os
from pathlib import Path

import pytest

from dqx.app.config import Config
from dqx.app.start import SAVED
from scripts import local

KEY = "sk-from-the-file"


@pytest.fixture(autouse=True)
def clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kept = {n: v for n, v in os.environ.items() if not n.startswith("DQX_")}
    # prepare() writes to the environment, so each test gets one of its own.
    monkeypatch.setattr(os, "environ", kept | {"DQX_WEB_DIR": str(tmp_path)})


def test_the_key_is_used_but_never_copied(tmp_path: Path) -> None:
    source, folder = tmp_path / "ds_api.txt", tmp_path / "data"
    source.write_text(KEY + "\r\n", encoding="utf-8-sig")
    local.prepare(folder, source)
    assert os.environ["DQX_MODEL_API_KEY"] == KEY
    token = (folder / local.TOKEN_FILE).read_text(encoding="utf-8").strip()
    assert os.environ["DQX_TOKEN_SHA256"] == hashlib.sha256(token.encode()).hexdigest()
    for path in folder.rglob("*"):
        assert not path.is_file() or KEY not in path.read_text(encoding="utf-8")
    # The next start keeps the token the owner already has.
    del os.environ["DQX_TOKEN_SHA256"]
    local.prepare(folder, source)
    assert (folder / local.TOKEN_FILE).read_text(encoding="utf-8").strip() == token
    assert os.environ["DQX_TOKEN_SHA256"] == hashlib.sha256(token.encode()).hexdigest()


def test_a_saved_setting_wins_over_the_extras(tmp_path: Path) -> None:
    source, folder = tmp_path / "ds_api.txt", tmp_path / "data"
    source.write_text(KEY, encoding="utf-8")
    folder.mkdir()
    (folder / SAVED).write_text("DQX_WEB_SEARCH=0\n", encoding="utf-8")
    local.prepare(folder, source)
    assert os.environ["DQX_WEB_SEARCH"] == "0"
    assert "mcp_servers.calendar" in os.environ["DQX_MCP_SERVERS"]


@pytest.mark.parametrize("text", ["", "  \n", "one two", "a\nb"])
def test_a_file_that_is_not_one_key_is_refused(tmp_path: Path, text: str) -> None:
    source = tmp_path / "ds_api.txt"
    source.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit, match="一行密钥"):
        local.key(source)
    with pytest.raises(SystemExit, match="没有找到"):
        local.key(tmp_path / "missing.txt")


def test_the_configuration_is_complete(
    tmp_path: Path,
) -> None:
    source, folder = tmp_path / "ds_api.txt", tmp_path / "data"
    source.write_text(KEY, encoding="utf-8")
    local.prepare(folder, source)
    config = Config.from_env()
    assert config.api_key == KEY and config.data_dir == folder and config.web_search
