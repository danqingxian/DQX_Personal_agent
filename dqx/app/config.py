import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from dqx.harness.usage import Rates
from dqx.model.openai import is_openai


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Missing {name}")
    return value


def _amount(key: str, default: float) -> float:
    amount = float(os.getenv(key, default))
    if not math.isfinite(amount) or amount < 0:
        raise ValueError(f"Invalid {key}")
    return amount


def _task_usd() -> float | None:
    """A quarter of the day unless set, so no single task can use up the day. 0 is off."""
    if "DQX_TASK_USD" in os.environ:
        return _amount("DQX_TASK_USD", 0) or None
    return _amount("DQX_DAILY_USD", 0) / 4 or None


@dataclass(frozen=True)
class Config:
    data_dir: Path
    host: str
    port: int
    token_sha256: str = field(repr=False)
    base_url: str
    model: str
    api_key: str = field(repr=False)
    web_dir: Path | None = None

    daily_usd: float | None = None
    rates: Rates = field(default_factory=Rates)
    mcp: list[dict[str, Any]] = field(default_factory=list, repr=False)
    sandbox: bool = False
    max_tokens: int = 4096
    main_bot: str = "dqx"
    computer: bool = False
    vision: bool = False
    openai: "OpenAI | None" = field(default=None, repr=False)
    link: "Link | None" = None
    desktop_socket: Path | None = None
    additional_digest: str | None = field(default=None, repr=False)
    web_search: bool = False
    # What one task may spend with everything it delegates. None is no limit.
    task_usd: float | None = None
    task_replies: int | None = 60

    def rates_for(self, model: str) -> Rates:
        if self.openai and is_openai(model):
            return self.openai.rates
        return self.rates

    @classmethod
    def from_env(cls) -> Self:
        digest = _required("DQX_TOKEN_SHA256").lower()
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid DQX_TOKEN_SHA256")
        additional = os.getenv("DQX_ADDITIONAL_TOKEN_SHA256") or None
        if additional and not re.fullmatch("[0-9a-f]{64}", additional):
            raise ValueError("Invalid DQX_ADDITIONAL_TOKEN_SHA256")
        port = int(_required("DQX_PORT"))
        if not 0 <= port <= 65535:
            raise ValueError("Invalid DQX_PORT")
        web_dir = os.getenv("DQX_WEB_DIR")
        return cls(
            Path(_required("DQX_DATA_DIR")),
            _required("DQX_HOST"),
            port,
            digest,
            _required("DQX_MODEL_BASE_URL"),
            _required("DQX_MODEL"),
            _required("DQX_MODEL_API_KEY"),
            Path(web_dir) if web_dir else None,
            _amount("DQX_DAILY_USD", 0) if "DQX_DAILY_USD" in os.environ else None,
            Rates(
                _amount("DQX_INPUT_USD_PER_M", Rates.input),
                _amount("DQX_CACHED_USD_PER_M", Rates.cached),
                _amount("DQX_OUTPUT_USD_PER_M", Rates.output),
            ),
            json.loads(os.getenv("DQX_MCP_SERVERS", "[]")),
            os.getenv("DQX_SANDBOX") == "1",
            int(os.getenv("DQX_MAX_TOKENS", "4096")),
            os.getenv("DQX_MAIN_BOT", "dqx"),
            os.getenv("DQX_COMPUTER") == "1",
            os.getenv("DQX_MODEL_VISION") == "1",
            OpenAI.from_env(),
            Link.from_env(Path(_required("DQX_DATA_DIR"))),
            Path(sock) if (sock := os.getenv("DQX_DESKTOP_SOCKET")) else None,
            additional,
            os.getenv("DQX_WEB_SEARCH") == "1",
            _task_usd(),
            int(_amount("DQX_TASK_REPLIES", 60)) or None,
        )


@dataclass(frozen=True)
class Link:
    """The encrypted link to the owner's computers: the relay DQX dials, the address
    pairing URIs give the Mac, and the file holding DQX's link key (0600)."""

    relay: str
    public: str
    key: Path

    @classmethod
    def from_env(cls, data_dir: Path) -> "Link | None":
        relay = os.getenv("DQX_LINK_RELAY", "").strip()
        if not relay:
            return None
        # The Mac may reach the relay by another address than DQX does, e.g. DQX on
        # the relay's loopback and the Mac through the public port.
        public = os.getenv("DQX_LINK_PUBLIC", "").strip() or relay
        for name, url in (("DQX_LINK_RELAY", relay), ("DQX_LINK_PUBLIC", public)):
            if urlsplit(url).scheme not in ("ws", "wss"):
                raise ValueError(f"Invalid {name}")
        return cls(relay, public, data_dir / "link.json")


@dataclass(frozen=True)
class OpenAI:
    """A second provider, for bots whose model starts with gpt-."""

    api_key: str = field(repr=False)
    model: str = "gpt-6.3-astra"
    base_url: str = "https://api.openai.com/v1"
    effort: str = "low"
    proxy: str | None = field(default=None, repr=False)
    # Standard-tier list prices for gpt-6.3-astra, USD per million tokens.
    rates: Rates = field(default_factory=lambda: Rates(8.0, 0.40, 40.0))

    @classmethod
    def from_env(cls) -> "OpenAI | None":
        key = os.getenv("DQX_OPENAI_API_KEY", "").strip()
        if not key and (path := os.getenv("DQX_OPENAI_KEY_FILE")):
            key = Path(path).read_text(encoding="utf-8").strip()
        if not key:
            return None
        effort = os.getenv("DQX_OPENAI_EFFORT", "low")
        if effort not in {"none", "minimal", "low", "medium", "high", "xhigh"}:
            raise ValueError("Invalid DQX_OPENAI_EFFORT")
        default = cls(key)
        model = os.getenv("DQX_OPENAI_MODEL", default.model)
        if not is_openai(model):
            raise ValueError("Invalid DQX_OPENAI_MODEL")
        return cls(
            key,
            model,
            os.getenv("DQX_OPENAI_BASE_URL", default.base_url),
            effort,
            os.getenv("DQX_OPENAI_PROXY") or None,
            Rates(
                _amount("DQX_OPENAI_INPUT_USD_PER_M", default.rates.input),
                _amount("DQX_OPENAI_CACHED_USD_PER_M", default.rates.cached),
                _amount("DQX_OPENAI_OUTPUT_USD_PER_M", default.rates.output),
            ),
        )
