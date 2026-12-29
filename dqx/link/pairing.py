"""Pairing: the URI the owner carries from dqx to the Mac, the hello inside the handshake,
and the one-time code DQX keeps open while the owner pairs."""

import hmac
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import parse_qs, urlencode, urlsplit

from .keys import b64u, device_id, unb64u

CODE_TTL = 600.0
CODE_MISSES = 5
_MAX_NAME = 64
_MAX_CODE = 128


class Pairing(Protocol):
    """Who the host lets in. DQX implements it over its events; tests keep it in memory."""

    def admits(self, device: str, key: bytes) -> bool:
        """Whether a device may start a handshake: paired and not revoked, or a code is open."""
        ...

    async def authorize(self, device: str, key: bytes, hello: dict[str, str]) -> bool:
        """The check after the handshake: a paired device, or a new one holding the open code."""
        ...


@dataclass(frozen=True)
class Offer:
    """What a pairing URI carries: where the relay is, who the host is, and the code."""

    server: str
    host: str
    key: bytes
    code: str
    name: str


def pairing_uri(offer: Offer) -> str:
    """`dqx://pair?v=1&server=…&host=…&key=…&code=…&name=…`, as main writes it."""
    query = urlencode(
        {
            "v": "1",
            "server": offer.server,
            "host": offer.host,
            "key": b64u(offer.key),
            "code": offer.code,
            "name": offer.name,
        }
    )
    return f"dqx://pair?{query}"


def parse_pairing_uri(uri: str) -> Offer:
    """Read a pairing URI; raises ValueError if it is not one or its key and host disagree."""
    parts = urlsplit(uri)
    query = {name: values[0] for name, values in parse_qs(parts.query).items()}
    if parts.scheme != "dqx" or parts.netloc != "pair" or query.get("v") != "1":
        raise ValueError("This is not a DQX pairing URI")
    for name in ("server", "host", "key", "code"):
        if not query.get(name):
            raise ValueError(f"The pairing URI has no {name}")
    if urlsplit(query["server"]).scheme not in ("ws", "wss"):
        raise ValueError("The pairing URI names an invalid relay")
    key = unb64u(query["key"])
    if len(key) != 32 or device_id(key) != query["host"]:
        raise ValueError("The pairing URI's key does not match its host")
    return Offer(
        query["server"],
        query["host"],
        key,
        query["code"],
        query.get("name", "")[:_MAX_NAME],
    )


def encode_hello(hello: dict[str, str]) -> bytes:
    """The handshake payload: `{name, pairingCode?}`."""
    return json.dumps(
        _check_hello(hello), ensure_ascii=False, separators=(",", ":")
    ).encode()


def decode_hello(data: bytes) -> dict[str, str]:
    """Read a handshake payload; raises ValueError or TypeError if it is malformed."""
    return _check_hello(json.loads(data.decode()) if data else {})


def _check_hello(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise TypeError("The handshake hello is not an object")
    hello: dict[str, str] = {}
    name, code = value.get("name"), value.get("pairingCode")
    if name is not None:
        if not isinstance(name, str) or len(name) > _MAX_NAME:
            raise ValueError("The device name is invalid")
        hello["name"] = name
    if code is not None:
        if not isinstance(code, str) or not 0 < len(code) <= _MAX_CODE:
            raise ValueError("The pairing code is invalid")
        hello["pairingCode"] = code
    return hello


@dataclass
class _Open:
    code: str
    expires_at: float
    misses: int = 0


class PairingCode:
    """The one pairing code that may be open: 18 random bytes, valid for 600 s, single use,
    closed after 5 wrong tries. It lives in memory only, so a restart closes it."""

    def __init__(self, now: Callable[[], float]) -> None:
        self._now = now
        self._open: _Open | None = None

    def open(self) -> tuple[str, float]:
        """A new code and when it expires; any code already open stops working."""
        self._open = _Open(b64u(secrets.token_bytes(18)), self._now() + CODE_TTL)
        return self._open.code, self._open.expires_at

    def is_open(self) -> bool:
        if self._open is not None and self._now() >= self._open.expires_at:
            self._open = None
        return self._open is not None

    def take(self, code: str | None) -> bool:
        """Whether `code` is the open code, which then closes; a wrong code counts as a miss."""
        if code is None or not self.is_open():
            return False
        assert self._open is not None
        if hmac.compare_digest(code.encode(), self._open.code.encode()):
            self._open = None
            return True
        self._open.misses += 1
        if self._open.misses >= CODE_MISSES:
            self._open = None
        return False
