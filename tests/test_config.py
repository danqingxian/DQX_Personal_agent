from pathlib import Path

import pytest

from dqx.app.config import Config


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DQX_DATA_DIR", ".")
    monkeypatch.setenv("DQX_HOST", "localhost")
    monkeypatch.setenv("DQX_PORT", "8000")
    monkeypatch.setenv("DQX_MODEL_BASE_URL", "http://localhost")
    monkeypatch.setenv("DQX_MODEL", "test")
    monkeypatch.setenv("DQX_TOKEN_SHA256", "A" * 64)
    monkeypatch.setenv("DQX_MODEL_API_KEY", "model-credential")
    for name in ("DQX_SMTP_HOST", "DQX_SMTP_PORT", "DQX_SMTP_SENDER"):
        monkeypatch.delenv(name, raising=False)


def test_credentials_are_required_and_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config.from_env()
    assert config.token_sha256 == "a" * 64
    assert config.api_key not in repr(config)
    assert config.token_sha256 not in repr(config)
    monkeypatch.setenv("DQX_MODEL_API_KEY", " ")
    with pytest.raises(ValueError, match="DQX_MODEL_API_KEY"):
        Config.from_env()
    monkeypatch.setenv("DQX_MODEL_API_KEY", config.api_key)
    monkeypatch.setenv("DQX_TOKEN_SHA256", "invalid")
    with pytest.raises(ValueError, match="DQX_TOKEN_SHA256"):
        Config.from_env()


@pytest.mark.parametrize("value", ["NaN", "-1", "inf"])
def test_reject_invalid_budget(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("DQX_DAILY_USD", value)
    with pytest.raises(ValueError, match="DQX_DAILY_USD"):
        Config.from_env()


def test_link_is_off_without_a_relay_and_checks_its_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DQX_LINK_RELAY", raising=False)
    monkeypatch.delenv("DQX_LINK_PUBLIC", raising=False)
    assert Config.from_env().link is None
    monkeypatch.setenv("DQX_LINK_RELAY", "ws://localhost:8787/v1/link")
    link = Config.from_env().link
    assert link is not None
    assert (link.relay, link.public) == ("ws://localhost:8787/v1/link",) * 2
    assert link.key == Path(".") / "link.json"
    monkeypatch.setenv("DQX_LINK_PUBLIC", "wss://relay.example/v1/link")
    link = Config.from_env().link
    assert link is not None and link.public == "wss://relay.example/v1/link"
    monkeypatch.setenv("DQX_LINK_PUBLIC", "https://relay.example/v1/link")
    with pytest.raises(ValueError, match="DQX_LINK_PUBLIC"):
        Config.from_env()
