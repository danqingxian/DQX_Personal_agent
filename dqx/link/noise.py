"""Noise_IK_25519_ChaChaPoly_SHA256, the handshake and transport between DQX and the Mac.

IK fits a link whose initiator already holds the responder's key from the pairing URI:
the first message carries the initiator's identity encrypted, and the responder answers
in one message. The remote static key must match the one the caller expects before any
transport message is read or written.
"""

import hashlib
import hmac

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from .keys import Identity, generate

PROTOCOL = b"Noise_IK_25519_ChaChaPoly_SHA256"
MAX_MESSAGE = 65535
_KEY = 32
_TAG = 16


class HandshakeError(Exception):
    """The handshake is out of order, malformed, or from an unexpected key."""


def prologue(connection: str, host: str, client: str) -> bytes:
    """Bind the handshake to one relay connection between two known devices."""
    for name, value in (("connection", connection), ("host", host), ("client", client)):
        if not value or "\0" in value:
            raise ValueError(f"{name} is not safe for a Noise prologue")
    return (
        f"DQX-LINK\0v=1\0connection={connection}\0host={host}\0client={client}".encode()
    )


class _Cipher:
    """A Noise CipherState: one key and a counting nonce."""

    def __init__(self, key: bytes) -> None:
        self._aead = ChaCha20Poly1305(key)
        self._nonce = 0

    def encrypt(self, ad: bytes, plain: bytes) -> bytes:
        sealed = self._aead.encrypt(self._next(), plain, ad)
        self._nonce += 1
        return sealed

    def decrypt(self, ad: bytes, sealed: bytes) -> bytes:
        plain = self._aead.decrypt(self._next(), sealed, ad)
        self._nonce += 1
        return plain

    def _next(self) -> bytes:
        return b"\0\0\0\0" + self._nonce.to_bytes(8, "little")


def _dh(private: bytes, public: bytes) -> bytes:
    try:
        return X25519PrivateKey.from_private_bytes(private).exchange(
            X25519PublicKey.from_public_bytes(public)
        )
    except ValueError as error:
        raise HandshakeError("The peer sent an unusable key") from error


def _hkdf(chaining: bytes, material: bytes) -> tuple[bytes, bytes]:
    temp = hmac.digest(chaining, material, "sha256")
    first = hmac.digest(temp, b"\x01", "sha256")
    return first, hmac.digest(temp, first + b"\x02", "sha256")


class NoiseIK:
    """One IK handshake and the transport keys it yields."""

    def __init__(
        self,
        *,
        initiator: bool,
        static: Identity,
        remote: bytes,
        prologue: bytes,
        ephemeral: Identity | None = None,
    ) -> None:
        """`remote` is the responder's key for an initiator, the expected initiator's key
        for a responder. `ephemeral` is fixed only by test vectors."""
        if len(remote) != _KEY:
            raise ValueError("An X25519 public key is 32 bytes")
        self._initiator = initiator
        self._static = static
        self._remote = remote
        self._ephemeral = ephemeral
        self._remote_ephemeral = b""
        # The protocol name is exactly HASHLEN bytes, so it is the initial hash as is.
        self._hash = PROTOCOL
        self._chaining = PROTOCOL
        self._cipher: _Cipher | None = None
        self._send: _Cipher | None = None
        self._receive: _Cipher | None = None
        self._step = 0
        self._mix_hash(prologue)
        self._mix_hash(remote if initiator else static.public)

    @property
    def ready(self) -> bool:
        return self._send is not None

    @property
    def handshake_hash(self) -> bytes:
        return self._hash

    def write(self, payload: bytes = b"") -> bytes:
        """The next handshake message, carrying `payload`."""
        self._expect(writing=True)
        ephemeral = self._ephemeral or generate()
        self._ephemeral = ephemeral
        out = ephemeral.public
        self._mix_hash(ephemeral.public)
        if self._initiator:
            self._mix_key(_dh(ephemeral.private, self._remote))
            out += self._encrypt_and_hash(self._static.public)
            self._mix_key(_dh(self._static.private, self._remote))
        else:
            self._mix_key(_dh(ephemeral.private, self._remote_ephemeral))
            self._mix_key(_dh(ephemeral.private, self._remote))
        out += self._encrypt_and_hash(payload)
        self._advance()
        return out

    def read(self, message: bytes) -> bytes:
        """The payload of the peer's handshake message."""
        self._expect(writing=False)
        if len(message) < _KEY + (_KEY + _TAG if not self._initiator else 0) + _TAG:
            raise HandshakeError("The handshake message is too short")
        self._remote_ephemeral = message[:_KEY]
        self._mix_hash(self._remote_ephemeral)
        rest = message[_KEY:]
        try:
            if self._initiator:
                assert self._ephemeral is not None
                self._mix_key(_dh(self._ephemeral.private, self._remote_ephemeral))
                self._mix_key(_dh(self._static.private, self._remote_ephemeral))
            else:
                self._mix_key(_dh(self._static.private, self._remote_ephemeral))
                remote = self._decrypt_and_hash(rest[: _KEY + _TAG])
                rest = rest[_KEY + _TAG :]
                if not hmac.compare_digest(remote, self._remote):
                    raise HandshakeError("The peer key does not match the paired key")
                self._mix_key(_dh(self._static.private, remote))
            payload = self._decrypt_and_hash(rest)
        except InvalidTag as error:
            raise HandshakeError("The handshake message does not decrypt") from error
        self._advance()
        return payload

    def encrypt(self, plain: bytes) -> bytes:
        """One transport message to the peer."""
        if self._send is None:
            raise HandshakeError("The handshake is not complete")
        if len(plain) + _TAG > MAX_MESSAGE:
            raise ValueError("A Noise message holds at most 65535 bytes")
        return self._send.encrypt(b"", plain)

    def decrypt(self, sealed: bytes) -> bytes:
        """One transport message from the peer; raises InvalidTag if it was altered."""
        if self._receive is None:
            raise HandshakeError("The handshake is not complete")
        return self._receive.decrypt(b"", sealed)

    def _expect(self, writing: bool) -> None:
        # The initiator writes message 1 and reads message 2; the responder the reverse.
        mine = 0 if self._initiator else 1
        if self._step >= 2 or (self._step == mine) != writing:
            raise HandshakeError("The handshake message is out of order")

    def _advance(self) -> None:
        self._step += 1
        if self._step == 2:
            first, second = _hkdf(self._chaining, b"")
            outgoing, incoming = (first, second) if self._initiator else (second, first)
            self._send, self._receive = _Cipher(outgoing), _Cipher(incoming)
            self._cipher = None

    def _mix_hash(self, data: bytes) -> None:
        self._hash = hashlib.sha256(self._hash + data).digest()

    def _mix_key(self, material: bytes) -> None:
        self._chaining, key = _hkdf(self._chaining, material)
        self._cipher = _Cipher(key)

    def _encrypt_and_hash(self, plain: bytes) -> bytes:
        assert self._cipher is not None, "IK mixes a key before any encrypted field"
        sealed = self._cipher.encrypt(self._hash, plain)
        self._mix_hash(sealed)
        return sealed

    def _decrypt_and_hash(self, sealed: bytes) -> bytes:
        assert self._cipher is not None, "IK mixes a key before any encrypted field"
        plain = self._cipher.decrypt(self._hash, sealed)
        self._mix_hash(sealed)
        return plain
