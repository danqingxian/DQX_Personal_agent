import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.exceptions import InvalidTag

from dqx.link.frames import Splitter
from dqx.link.keys import Identity, b64u, derive, device_id, generate
from dqx.link.noise import PROTOCOL, HandshakeError, NoiseIK, prologue
from dqx.link.pairing import Offer, pairing_uri

VECTORS = Path(__file__).parent / "vectors"


def load(name: str) -> dict[str, Any]:
    return json.loads((VECTORS / name).read_text())


def key(vector: dict[str, Any], name: str) -> Identity:
    return derive(bytes.fromhex(vector[name]))


def exchange(
    initiator: NoiseIK, responder: NoiseIK, messages: list[dict[str, Any]]
) -> None:
    """Replay `messages`, alternating sides as the vector lists them."""
    for number, expected in enumerate(messages):
        sender, receiver = (
            (initiator, responder)
            if expected["from"] == "initiator"
            else (responder, initiator)
        )
        payload = bytes.fromhex(expected["payload"])
        if number < 2:
            sealed, opened = sender.write(payload), receiver.read
        else:
            sealed, opened = sender.encrypt(payload), receiver.decrypt
        assert sealed.hex() == expected["ciphertext"], f"message {number}"
        assert opened(sealed) == payload


def test_cacophony_vector_for_this_exact_protocol() -> None:
    (vector,) = load("cacophony_ik.json")["vectors"]
    assert vector["protocol_name"].encode() == PROTOCOL
    initiator_static, responder_static = (
        key(vector, "init_static"),
        key(vector, "resp_static"),
    )
    assert responder_static.public.hex() == vector["init_remote_static"]
    initiator = NoiseIK(
        initiator=True,
        static=initiator_static,
        remote=responder_static.public,
        prologue=bytes.fromhex(vector["init_prologue"]),
        ephemeral=key(vector, "init_ephemeral"),
    )
    responder = NoiseIK(
        initiator=False,
        static=responder_static,
        remote=initiator_static.public,
        prologue=bytes.fromhex(vector["resp_prologue"]),
        ephemeral=key(vector, "resp_ephemeral"),
    )
    messages = [
        {**message, "from": "initiator" if number % 2 == 0 else "responder"}
        for number, message in enumerate(vector["messages"])
    ]
    exchange(initiator, responder, messages)
    assert initiator.ready and responder.ready
    assert initiator.handshake_hash.hex() == vector["handshake_hash"]
    assert responder.handshake_hash.hex() == vector["handshake_hash"]


@pytest.mark.parametrize(
    "case", load("noise_ik.json")["cases"], ids=lambda case: case["connection"]
)
def test_vectors_from_mains_noise_ts(case: dict[str, Any]) -> None:
    host, client = (
        derive(bytes.fromhex(case[side]["static"])) for side in ("host", "client")
    )
    for side, identity in (("host", host), ("client", client)):
        assert b64u(identity.public) == case[side]["public"]
        assert device_id(identity.public) == case[side]["device"]
    bound = prologue(
        case["connection"], case["host"]["device"], case["client"]["device"]
    )
    assert bound.hex() == case["prologue"]
    initiator = NoiseIK(
        initiator=True,
        static=client,
        remote=host.public,
        prologue=bound,
        ephemeral=derive(bytes.fromhex(case["client"]["ephemeral"])),
    )
    responder = NoiseIK(
        initiator=False,
        static=host,
        remote=client.public,
        prologue=bound,
        ephemeral=derive(bytes.fromhex(case["host"]["ephemeral"])),
    )
    roles = {"client": "initiator", "host": "responder"}
    exchange(
        initiator,
        responder,
        [{**message, "from": roles[message["from"]]} for message in case["messages"]],
    )
    if "fragmented" in case:
        fragmented = case["fragmented"]
        data = bytes(index % 251 for index in range(fragmented["size"]))
        fragments = Splitter().split(data)
        assert len(fragments) == len(fragmented["frames"])
        for fragment, expected in zip(fragments, fragmented["frames"], strict=True):
            assert fragment[:17].hex() == expected["header"]
            assert len(fragment) == expected["length"]
            sealed = initiator.encrypt(fragment)
            assert hashlib.sha256(sealed).hexdigest() == expected["ciphertext_sha256"]


def test_pairing_uri_matches_mains() -> None:
    vectors = load("noise_ik.json")
    host = vectors["cases"][0]["host"]
    offer = Offer(
        "wss://relay.example/v1/link",
        host["device"],
        derive(bytes.fromhex(host["static"])).public,
        "AAECAwQFBgcICQoLDA0ODxAR",
        "DQX 的服务器",
    )
    assert pairing_uri(offer) == vectors["pairing_uri"]


def pair() -> tuple[NoiseIK, NoiseIK]:
    host, client = generate(), generate()
    bound = prologue("c", "h", "d")
    return (
        NoiseIK(initiator=True, static=client, remote=host.public, prologue=bound),
        NoiseIK(initiator=False, static=host, remote=client.public, prologue=bound),
    )


def test_responder_refuses_a_key_other_than_the_expected_one() -> None:
    host, client, stranger = generate(), generate(), generate()
    bound = prologue("c", "h", "d")
    initiator = NoiseIK(
        initiator=True, static=stranger, remote=host.public, prologue=bound
    )
    responder = NoiseIK(
        initiator=False, static=host, remote=client.public, prologue=bound
    )
    with pytest.raises(HandshakeError, match="does not match"):
        responder.read(initiator.write(b"hello"))


def test_initiator_refuses_a_responder_without_the_paired_key() -> None:
    host, client, impostor = generate(), generate(), generate()
    bound = prologue("c", "h", "d")
    initiator = NoiseIK(
        initiator=True, static=client, remote=host.public, prologue=bound
    )
    responder = NoiseIK(
        initiator=False, static=impostor, remote=client.public, prologue=bound
    )
    with pytest.raises(HandshakeError):
        responder.read(initiator.write())


def test_a_different_prologue_fails_the_handshake() -> None:
    host, client = generate(), generate()
    initiator = NoiseIK(
        initiator=True,
        static=client,
        remote=host.public,
        prologue=prologue("c1", "h", "d"),
    )
    responder = NoiseIK(
        initiator=False,
        static=host,
        remote=client.public,
        prologue=prologue("c2", "h", "d"),
    )
    with pytest.raises(HandshakeError, match="does not decrypt"):
        responder.read(initiator.write())


def test_handshake_messages_out_of_order_are_refused() -> None:
    initiator, responder = pair()
    with pytest.raises(HandshakeError, match="out of order"):
        responder.write()
    with pytest.raises(HandshakeError, match="out of order"):
        initiator.read(b"\0" * 64)
    first = initiator.write()
    with pytest.raises(HandshakeError, match="out of order"):
        initiator.write()
    responder.read(first)
    initiator.read(responder.write())
    with pytest.raises(HandshakeError, match="out of order"):
        initiator.read(b"\0" * 64)
    with pytest.raises(HandshakeError, match="not complete"):
        NoiseIK(
            initiator=True, static=generate(), remote=generate().public, prologue=b""
        ).encrypt(b"x")


def test_altered_or_replayed_transport_messages_fail() -> None:
    initiator, responder = pair()
    responder.read(initiator.write())
    initiator.read(responder.write())
    sealed = initiator.encrypt(b"run the job")
    altered = bytes([sealed[0] ^ 1]) + sealed[1:]
    with pytest.raises(InvalidTag):
        responder.decrypt(altered)
    assert responder.decrypt(sealed) == b"run the job"
    with pytest.raises(InvalidTag):
        responder.decrypt(sealed)


def test_prologue_refuses_unsafe_values() -> None:
    with pytest.raises(ValueError, match="connection"):
        prologue("", "h", "d")
    with pytest.raises(ValueError, match="client"):
        prologue("c", "h", "d\0x")
