"""Control frames for the relay and DSBF fragments for the encrypted tunnel."""

import json
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

VERSION = 1
LINK_PATH = "/v1/link"
RELAY_CAPABILITY = "transport.relay"
MAX_RELAY_FRAME = 1024 * 1024
CHUNK = 48 * 1024
# A job archive can occupy about 12 MiB before fragmentation.
MAX_MESSAGE = 16 * 1024 * 1024
ASSEMBLY_TTL = 30.0

CONTROL_TYPES = frozenset(
    {
        "hello",
        "hello.ack",
        "connect.request",
        "connect.incoming",
        "connect.accepted",
        "connect.rejected",
        "secure.handshake",
        "relay",
        "ping",
        "pong",
        "error",
    }
)
MESSAGE_TYPES = frozenset({"rpc.request", "rpc.response", "rpc.error", "event"})

_MAGIC = b"DSBF"
_FRAGMENT_VERSION = 1
# magic, version, message id, index, total, total bytes; big-endian like a DataView.
_HEADER = struct.Struct(">4sBIHHI")
_MAX_ASSEMBLIES = 8


class FrameError(ValueError):
    """A frame or message that does not follow the wire format."""


@dataclass(frozen=True)
class Frame:
    """A control frame or a tunnel message: both use the same envelope."""

    type: str
    payload: dict[str, Any]
    id: str = field(default_factory=lambda: str(uuid4()))


def encode(frame: Frame) -> str:
    """The JSON text of a frame."""
    return json.dumps(
        {
            "v": VERSION,
            "id": frame.id,
            "type": frame.type,
            # Nothing reads the timestamp: the relay only checks that it is a number.
            "timestamp": int(time.time() * 1000),
            "payload": frame.payload,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def control(type: str, payload: dict[str, Any]) -> str:
    """A relay control frame as text."""
    if type not in CONTROL_TYPES:
        raise FrameError(f"Unknown control frame type {type}")
    return encode(Frame(type, payload))


def message(type: str, payload: dict[str, Any], id: str | None = None) -> bytes:
    """A tunnel message as UTF-8 bytes."""
    if type not in MESSAGE_TYPES:
        raise FrameError(f"Unknown message type {type}")
    frame = Frame(type, payload) if id is None else Frame(type, payload, id)
    return encode(frame).encode()


def parse_control(text: str) -> Frame:
    """Read a relay control frame; raises FrameError if it is malformed."""
    return _parse(text, CONTROL_TYPES)


def parse_message(data: bytes) -> Frame:
    """Read a tunnel message; raises FrameError if it is malformed."""
    try:
        text = data.decode()
    except UnicodeDecodeError as error:
        raise FrameError("A message is not UTF-8") from error
    return _parse(text, MESSAGE_TYPES)


def _parse(text: str, types: frozenset[str]) -> Frame:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise FrameError("A frame is not JSON") from error
    if not (
        isinstance(value, dict)
        and type(value.get("v")) is int
        and value["v"] == VERSION
        and isinstance(value.get("id"), str)
        and value["id"]
        and isinstance(value.get("type"), str)
        and value["type"] in types
        and isinstance(value.get("timestamp"), int | float)
        and not isinstance(value.get("timestamp"), bool)
        and isinstance(value.get("payload"), dict)
    ):
        raise FrameError("Invalid frame envelope")
    return Frame(value["type"], value["payload"], value["id"])


class Splitter:
    """Cut a message into DSBF fragments that each fit one Noise transport message."""

    def __init__(self) -> None:
        self._next = 1

    def split(self, data: bytes) -> list[bytes]:
        if len(data) > MAX_MESSAGE:
            raise FrameError("A message is larger than 16 MiB")
        if len(data) <= CHUNK:
            return [data]
        number = self._next
        self._next = 1 if number == 0xFFFF_FFFF else number + 1
        total = -(-len(data) // CHUNK)
        return [
            _HEADER.pack(_MAGIC, _FRAGMENT_VERSION, number, index, total, len(data))
            + data[index * CHUNK : (index + 1) * CHUNK]
            for index in range(total)
        ]


@dataclass
class _Assembly:
    total: int
    size: int
    updated: float
    chunks: list[bytes]


class Joiner:
    """Reassemble DSBF fragments in order within the message size and time limits."""

    def __init__(self, now: Callable[[], float]) -> None:
        self._now = now
        self._assemblies: dict[int, _Assembly] = {}

    def join(self, frame: bytes) -> bytes | None:
        """The whole message once its last fragment arrives, otherwise None."""
        now = self._now()
        for number, assembly in list(self._assemblies.items()):
            if now - assembly.updated > ASSEMBLY_TTL:
                del self._assemblies[number]
        if not frame.startswith(_MAGIC):
            return frame
        if len(frame) < _HEADER.size or frame[4] != _FRAGMENT_VERSION:
            raise FrameError("A fragment header is invalid")
        _, _, number, index, total, size = _HEADER.unpack_from(frame)
        if (
            number == 0
            or total < 2
            or index >= total
            or size <= CHUNK
            or size > MAX_MESSAGE
            or total != -(-size // CHUNK)
        ):
            raise FrameError("A fragment header is invalid")
        chunk = frame[_HEADER.size :]
        if len(chunk) != min(CHUNK, size - index * CHUNK):
            raise FrameError("A fragment has the wrong length")
        assembly = self._assemblies.get(number)
        if assembly is None:
            if index != 0 or len(self._assemblies) >= _MAX_ASSEMBLIES:
                raise FrameError("A fragment arrived out of sequence")
            assembly = self._assemblies[number] = _Assembly(total, size, now, [])
        if (assembly.total, assembly.size, len(assembly.chunks)) != (
            total,
            size,
            index,
        ):
            del self._assemblies[number]
            raise FrameError("A fragment arrived out of sequence")
        assembly.chunks.append(chunk)
        assembly.updated = now
        if len(assembly.chunks) < total:
            return None
        del self._assemblies[number]
        return b"".join(assembly.chunks)
