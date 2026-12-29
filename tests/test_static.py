import hashlib
from pathlib import Path

import httpx
import pytest

from dqx.app.http import create_app
from dqx.app.main import SystemClock
from dqx.harness.agent import ChatAgent
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from tests.fake import FakeModel


@pytest.fixture
def web_dir(tmp_path: Path) -> Path:
    web = tmp_path / "dist"
    web.mkdir()
    (web / "index.html").write_text("app shell")
    (web / "asset.js").write_text("script")
    (web / "api").mkdir()
    (web / "api" / "missing").write_text("unreachable")
    (tmp_path / "outside").write_text("outside the web root")
    (web / "escaped").symlink_to(tmp_path / "outside")
    return web


async def test_web_routes_and_api_are_disjoint(tmp_path: Path, web_dir: Path) -> None:
    auth = {"Authorization": "Bearer test-only"}
    async with (
        SQLiteStore(tmp_path, SystemClock()) as store,
        Runtime(store, ChatAgent(FakeModel())) as runtime,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=create_app(
                    runtime, hashlib.sha256(b"test-only").hexdigest(), web_dir
                )
            ),
            base_url="http://test",
        ) as client,
    ):
        assert (await client.get("/asset.js")).text == "script"
        bundle = "export const version = 1;\n" + "/* compiled module */\n" * 500
        (web_dir / "client.js").write_bytes(bundle.encode())
        compressed = await client.get("/client.js", headers={"Accept-Encoding": "gzip"})
        assert compressed.headers["content-encoding"] == "gzip"
        assert compressed.text == bundle
        plain = await client.get("/client.js", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in plain.headers and plain.text == bundle
        for path in ("/", "/chat/main", "/apiary", "/escaped", "/%2e%2e/outside"):
            response = await client.get(path)
            assert response.status_code == 200
            assert response.text == "app shell"
        for path in ("/api", "/api/missing"):
            assert (await client.get(path)).status_code == 401
            response = await client.get(path, headers=auth)
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "not_found"
        assert (
            await client.get("/api/sessions/main/snapshot", headers=auth)
        ).status_code == 200
