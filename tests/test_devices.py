import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from dqx.app import push as pushing
from dqx.app.commands import emit
from dqx.app.devices import Devices
from dqx.app.http import create_app, frames
from dqx.app.push import Push
from dqx.harness.agent import ChatAgent
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand
from evals.clock import Clock
from tests.fake import FakeModel

OWNER = "test-only"
FCM = "https://fcm.googleapis.com/fcm/send/abc"
PAGE = "https://dqx.example.com"


class World:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self.pushed: list[httpx.Request] = []
        self.answer = 201
        self.devices = Devices(store)
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._service))
        self.push = Push(store, self.http)
        self.runtime = Runtime(store, ChatAgent(FakeModel()))
        app = create_app(
            self.runtime,
            hashlib.sha256(OWNER.encode()).hexdigest(),
            devices=self.devices,
            push=self.push,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )

    def _service(self, request: httpx.Request) -> httpx.Response:
        self.pushed.append(request)
        return httpx.Response(self.answer)

    async def ask(
        self, method: str, path: str, token: str | None = OWNER, body: object = None
    ) -> httpx.Response:
        headers = {"Origin": PAGE}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return await self.client.request(method, path, headers=headers, json=body)

    async def phone(self, name: str = "我的手机") -> tuple[str, str]:
        code = (await self.ask("POST", "/api/devices/code")).json()["code"]
        said = await self.ask(
            "POST", "/api/devices/claim", None, {"code": code, "name": name}
        )
        assert said.status_code == 200, said.text
        return said.json()["token"], said.json()["device"]["id"]

    async def tell(self, event: str, **data: object) -> None:
        now = self.store.clock.now()
        await self.store.transaction(
            lambda db: emit(db, "main", "main", event, data, now)
        )

    async def tick(self) -> int:
        before = len(self.pushed)
        self.store.clock.time += 5  # type: ignore[attr-defined]
        await self.push.tick()
        return len(self.pushed) - before


@asynccontextmanager
async def world(path: Path) -> AsyncIterator[World]:
    async with SQLiteStore(path, Clock(1_800_000_000)) as store:
        one = World(store)
        await one.devices.setup()
        await one.push.setup()
        async with one.http, one.client:
            yield one


async def test_a_phone_gets_its_own_token_and_loses_only_that(tmp_path: Path) -> None:
    async with world(tmp_path) as dqx:
        phone, first = await dqx.phone()
        tablet, second = await dqx.phone("平板")
        assert (await dqx.ask("GET", "/api/devices", phone)).json()["current"] == first
        listed = (await dqx.ask("GET", "/api/devices")).json()
        assert [d["name"] for d in listed["devices"]] == ["我的手机", "平板"]
        assert phone not in json.dumps(listed)
        saved = await asyncio.to_thread(
            lambda: b"".join(f.read_bytes() for f in tmp_path.iterdir())
        )
        assert first.encode() in saved and phone.encode() not in saved

        assert (await dqx.ask("DELETE", f"/api/devices/{first}")).status_code == 200
        assert (await dqx.ask("GET", "/api/devices", phone)).status_code == 401
        assert (await dqx.ask("GET", "/api/devices", tablet)).status_code == 200
        assert (await dqx.ask("GET", "/api/devices")).status_code == 200
        assert (await dqx.ask("DELETE", f"/api/devices/{first}")).status_code == 404
        # A device may remove itself, not another.
        third = (await dqx.phone("旧手机"))[1]
        refused = await dqx.ask("DELETE", f"/api/devices/{third}", tablet)
        assert refused.status_code == 403
        assert (
            await dqx.ask("DELETE", f"/api/devices/{second}", tablet)
        ).status_code == 200
        assert (await dqx.ask("GET", "/api/devices", tablet)).status_code == 401
    async with world(tmp_path) as again:
        assert (await again.ask("GET", "/api/devices", phone)).status_code == 401
        names = (await again.ask("GET", "/api/devices")).json()["devices"]
        assert [d["name"] for d in names] == ["旧手机"]


async def test_a_code_works_once_for_ten_minutes_and_closes_when_guessed_at(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as dqx:

        async def claim(code: object, name: object = "x") -> int:
            body = {"code": code, "name": name}
            return (await dqx.ask("POST", "/api/devices/claim", None, body)).status_code

        async def code() -> str:
            return (await dqx.ask("POST", "/api/devices/code")).json()["code"]

        assert await claim("anything") == 404
        first = await code()
        assert await claim(first, "") == 400 and await claim(first, "x" * 41) == 400
        assert await claim(None) == 400
        assert await claim(first) == 200
        assert await claim(first) == 404
        late = await code()
        dqx.store.clock.time += 601  # type: ignore[attr-defined]
        assert await claim(late) == 404
        guessed = await code()
        for _ in range(5):
            assert await claim("wrong") == 404
        assert await claim(guessed) == 404
        # Nobody without the access token can open a code in the first place.
        assert (await dqx.ask("POST", "/api/devices/code", None)).status_code == 401


async def test_a_lost_phone_cannot_let_anything_else_in(tmp_path: Path) -> None:
    async with world(tmp_path) as dqx:
        phone, _ = await dqx.phone()
        for path in ("/api/devices/code", "/api/computers/pairing"):
            refused = await dqx.ask("POST", path, phone)
            assert refused.status_code == 403, path
            assert refused.json()["error"]["code"] == "owner_only"
        assert (
            await dqx.ask("GET", "/api/sessions/main/snapshot", phone)
        ).status_code == 200


async def test_a_stream_already_open_ends_with_the_device(tmp_path: Path) -> None:
    async with world(tmp_path) as dqx:
        _, phone = await dqx.phone()
        stream = frames(dqx.runtime, "main", 0, lambda: dqx.devices.active(phone))
        assert await anext(stream) == ": open\n\n"
        waiting = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        await dqx.devices.revoke(phone)
        await dqx.tell("notify.delivered", id="n1", summary="秘密")
        dqx.runtime._notify("main")
        with pytest.raises(StopAsyncIteration):
            await waiting


async def test_a_knock_is_signed_and_says_nothing(tmp_path: Path) -> None:
    async with world(tmp_path) as dqx:
        phone, _ = await dqx.phone()
        assert (await dqx.ask("POST", "/api/devices/push", phone)).json() == {
            "sent": False
        }
        body = {"endpoint": FCM}
        assert (
            await dqx.ask("PUT", "/api/devices/push", None, body)
        ).status_code == 401
        # The owner's own token names no device to knock on.
        assert (
            await dqx.ask("PUT", "/api/devices/push", OWNER, body)
        ).status_code == 409
        assert (await dqx.ask("PUT", "/api/devices/push", phone, body)).json() == {
            "push": True
        }
        await dqx.tell(
            "notify.delivered", id="n1", title="体检", summary="体检结果出来了"
        )
        assert await dqx.tick() == 1
        request = dqx.pushed[0]
        assert request.content == b"" and "体检" not in str(request.headers)
        scheme, _, rest = request.headers["authorization"].partition(" ")
        token, key = (part.split("=", 1)[1] for part in rest.split(", "))
        assert scheme == "vapid"
        head, claims, signature = token.split(".")

        def raw(text: str) -> bytes:
            return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

        assert json.loads(raw(claims)) == {
            "aud": "https://fcm.googleapis.com",
            "exp": int(dqx.store.clock.now()) + 12 * 3600,
            "sub": PAGE,
        }
        listed = (await dqx.ask("GET", "/api/devices", phone)).json()
        assert key == listed["push_key"] and listed["devices"][0]["push"]
        both = raw(signature)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw(key)).verify(
            encode_dss_signature(int.from_bytes(both[:32]), int.from_bytes(both[32:])),
            f"{head}.{claims}".encode(),
            ec.ECDSA(hashes.SHA256()),
        )
        # Once is enough, also after a restart.
        assert await dqx.tick() == 0
    async with world(tmp_path) as again:
        again.store.clock.time += 20  # type: ignore[attr-defined]
        assert await again.tick() == 0
        assert again.push.public == key


async def test_a_card_knocks_only_when_it_is_left_waiting(tmp_path: Path) -> None:
    async with world(tmp_path) as dqx:
        phone, _ = await dqx.phone()
        await dqx.ask("PUT", "/api/devices/push", phone, {"endpoint": FCM})
        await dqx.tell("interaction.requested", id="answered", kind="approval")
        await dqx.tell("interaction.requested", id="waiting", kind="approval")
        assert await dqx.tick() == 0
        await dqx.tell("interaction.resolved", id="answered")
        dqx.store.clock.time += 30  # type: ignore[attr-defined]
        assert await dqx.tick() == 1
        assert await dqx.tick() == 0
        rows = await dqx.store.transaction(
            lambda db: [k for (k,) in db.execute("SELECT id FROM pushes")], read=True
        )
        assert rows == ["card:waiting"]


async def test_a_gone_browser_is_dropped_and_a_failing_service_gets_a_rest(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as dqx:
        phone, _ = await dqx.phone()
        await dqx.ask("PUT", "/api/devices/push", phone, {"endpoint": FCM})
        await dqx.tell("notify.delivered", id="n1")
        dqx.answer = 500
        assert await dqx.tick() == 1
        assert await dqx.tick() == 0
        dqx.store.clock.time += 60  # type: ignore[attr-defined]
        dqx.answer = 410
        assert await dqx.tick() == 1
        listed = (await dqx.ask("GET", "/api/devices", phone)).json()
        assert listed["devices"][0]["push"] is False
        dqx.store.clock.time += 60  # type: ignore[attr-defined]
        assert await dqx.tick() == 0


@pytest.mark.parametrize(
    "address",
    [
        "http://fcm.googleapis.com/x",
        "https://localhost/x",
        "https://192.168.1.1/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evil-push.apple.com.example/x",
        "https://notpush.apple.com/x",
        "https://fcm.googleapis.com:8443/x",
        "https://fcm.googleapis.com:x/x",
        "https://me@fcm.googleapis.com/x",
        "https://" + "a" * 2000,
        None,
        7,
    ],
)
def test_dqx_calls_only_a_push_service(address: object) -> None:
    with pytest.raises(InvalidCommand):
        pushing.endpoint(address)


@pytest.mark.parametrize(
    "address",
    [
        FCM,
        "https://web.push.apple.com/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://wns2-sg2p.notify.windows.com/w/?token=abc",
    ],
)
def test_the_real_services_are_accepted(address: str) -> None:
    assert pushing.endpoint(address) == address
