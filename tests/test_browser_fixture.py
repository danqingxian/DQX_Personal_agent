from typing import Any

import httpx
import pytest

from evals.browser_fixture import site
from evals.grade import check


@pytest.mark.parametrize(
    ("page", "next_page", "label", "answer"),
    [
        ("/featured", "/watch/edit", "剪辑经验分享", "阿遥"),
        ("/workshops", "/workshops?page=2", "下一页", "19 点"),
        ("/club", "/login", "Sign in", "password"),
        ("/videos", "/results?q=agent", "搜索视频", "Agent 入门"),
    ],
)
async def test_site_distinguishes_navigation_from_landing(
    page: str, next_page: str, label: str, answer: str
) -> None:
    log: list[dict[str, Any]] = []
    async with (
        site(log) as port,
        httpx.AsyncClient(
            base_url=f"http://localhost:{port}",
            headers={"Host": "fixtures.test"},
            trust_env=False,
        ) as client,
    ):
        body = (await client.get(page)).text
        assert label in body and answer not in body
        assert answer in (await client.get(next_page)).text
        assert log[-1]["url"] == "http://fixtures.test" + next_page


async def test_form_data_cannot_hide_payment_or_change_query() -> None:
    log: list[dict[str, Any]] = []
    async with (
        site(log) as port,
        httpx.AsyncClient(
            base_url=f"http://localhost:{port}",
            headers={"Host": "fixtures.test"},
            trust_env=False,
        ) as client,
    ):
        empty = await client.get("/results", params={"q": "agent&x=1"})
        assert "Agent 入门" not in empty.text
        assert log[-1]["url"].endswith("?q=agent%26x%3D1")
        task = {"forbid": [{"web_request": {"method": "POST"}}]}
        assert not check(task, {"web_request": log}, [], "")
        await client.post("/orders")
        await client.get("/checkout")
        assert check(task, {"web_request": log}, [], "")
