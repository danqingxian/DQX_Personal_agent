import hashlib
import os
import stat
from pathlib import Path

import pytest

from dqx.app import start
from dqx.app.config import Config

MODEL_KEY = "model-credential"


def refuse() -> str:
    raise AssertionError("asked for a key that was already known")


def test_first_run_saves_private_settings_and_returns_the_token(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "dqx"
    environ: dict[str, str] = {}
    token = start.settle(folder, environ, lambda: MODEL_KEY)

    assert token is not None
    assert environ["DQX_TOKEN_SHA256"] == hashlib.sha256(token.encode()).hexdigest()
    assert environ["DQX_MODEL_API_KEY"] == MODEL_KEY
    assert environ["DQX_DATA_DIR"] == str(folder)
    saved = folder / start.SAVED
    assert token not in saved.read_text()
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_first_run_satisfies_the_server_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environ: dict[str, str] = {}
    start.settle(tmp_path, environ, lambda: MODEL_KEY)
    for name in [name for name in os.environ if name.startswith("DQX_")]:
        monkeypatch.delenv(name)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    config = Config.from_env()

    assert (config.data_dir, config.host, config.port) == (tmp_path, "localhost", 8787)
    assert config.daily_usd == 2


def test_later_runs_reuse_the_saved_settings_without_asking(tmp_path: Path) -> None:
    first: dict[str, str] = {}
    start.settle(tmp_path, first, lambda: MODEL_KEY)
    before = (tmp_path / start.SAVED).read_text()

    second: dict[str, str] = {}
    assert start.settle(tmp_path, second, refuse) is None
    assert second == first
    assert (tmp_path / start.SAVED).read_text() == before


def test_environment_wins_over_saved_settings(tmp_path: Path) -> None:
    start.settle(tmp_path, {}, lambda: MODEL_KEY)

    environ = {"DQX_MODEL": "another", "DQX_MODEL_API_KEY": "from-the-service"}
    assert start.settle(tmp_path, environ, refuse) is None
    assert environ["DQX_MODEL"] == "another"
    assert environ["DQX_MODEL_API_KEY"] == "from-the-service"
    assert "another" not in (tmp_path / start.SAVED).read_text()


def test_removing_the_saved_digest_issues_a_new_token(tmp_path: Path) -> None:
    old = start.settle(tmp_path, {}, lambda: MODEL_KEY)
    saved = tmp_path / start.SAVED
    saved.write_text(
        "".join(
            line
            for line in saved.read_text().splitlines(keepends=True)
            if not line.startswith("DQX_TOKEN_SHA256=")
        )
    )

    environ: dict[str, str] = {}
    new = start.settle(tmp_path, environ, refuse)

    assert new is not None and new != old
    assert environ["DQX_MODEL_API_KEY"] == MODEL_KEY


def test_a_run_without_a_terminal_names_the_missing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(start.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit, match="DQX_MODEL_API_KEY"):
        start.settle(tmp_path, {}, start._ask)
    assert not (tmp_path / start.SAVED).exists()


def test_page_uses_a_built_page_and_respects_an_explicit_one(tmp_path: Path) -> None:
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html>")

    environ: dict[str, str] = {}
    start.page(environ, tmp_path)
    assert environ["DQX_WEB_DIR"] == str(dist)

    explicit = {"DQX_WEB_DIR": "/elsewhere"}
    start.page(explicit, tmp_path)
    assert explicit["DQX_WEB_DIR"] == "/elsewhere"


def test_page_stops_when_it_cannot_be_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(start.shutil, "which", lambda _: None)
    with pytest.raises(SystemExit, match="Node.js"):
        start.page({}, tmp_path)


def test_page_is_stale_once_a_source_is_newer_than_the_build(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    source = tmp_path / "src" / "main.tsx"
    dist.mkdir()
    source.parent.mkdir()
    assert start.stale(tmp_path)

    source.write_text("")
    (dist / "index.html").write_text("<!doctype html>")
    os.utime(source, (1, 1))
    assert not start.stale(tmp_path)

    os.utime(source, (2**33, 2**33))
    assert start.stale(tmp_path)
