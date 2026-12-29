"""A device's identity: its X25519 key pair, and the id and token the relay knows it by."""

import base64
import hashlib
import json
import os
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

_B64U = re.compile(r"[A-Za-z0-9_-]*")


@dataclass(frozen=True)
class Identity:
    private: bytes
    public: bytes


def derive(private: bytes) -> Identity:
    """The identity whose X25519 private key is `private`."""
    if len(private) != 32:
        raise ValueError("An X25519 private key is 32 bytes")
    key = X25519PrivateKey.from_private_bytes(private)
    return Identity(private, key.public_key().public_bytes_raw())


def generate() -> Identity:
    """A fresh random identity."""
    return derive(X25519PrivateKey.generate().private_bytes_raw())


def device_id(public: bytes) -> str:
    """The id derived from a public key, so the relay can check one against the other."""
    if len(public) != 32:
        raise ValueError("An X25519 public key is 32 bytes")
    return "d-" + b64u(hashlib.sha256(public).digest()[:16])


def b64u(data: bytes) -> str:
    """Unpadded base64url for device identities and relay registrations."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text: str) -> bytes:
    """Decode unpadded base64url; anything else raises ValueError."""
    if not _B64U.fullmatch(text) or len(text) % 4 == 1:
        raise ValueError("Invalid base64url text")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def load_or_create(path: Path) -> tuple[Identity, str]:
    """This device's identity and relay token, created on first use in a 0600 file."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        identity, token = generate(), b64u(secrets.token_bytes(32))
        write_private(path, {"private": b64u(identity.private), "token": token})
        return identity, token
    return derive(unb64u(saved["private"])), saved["token"]


def write_private(path: Path, data: Mapping[str, object]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    # A leftover temp file keeps its old mode under O_TRUNC, so start from nothing.
    temp.unlink(missing_ok=True)
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(data, file)
    os.replace(temp, path)
