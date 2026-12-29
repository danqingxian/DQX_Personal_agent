"""Exercise the real public reader with a synthetic transport, never a GitHub account."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from dqx.app.sources.public_github import Data, GitHub, GitHubError

REPO = "demo/desk"
SHA = "a" * 40
PR = {
    "number": 7,
    "html_url": f"https://github.com/{REPO}/pull/7",
    "state": "open",
    "head": {"sha": SHA},
    "title": "修正旅行日期",
}
CHECK = {
    "id": 1,
    "name": "行程测试",
    "head_sha": SHA,
    "status": "completed",
    "conclusion": "success",
}
STATUS = {"id": 2, "context": "preview", "description": "done", "state": "success"}


@pytest.fixture
async def transport(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    dns = AsyncMock(return_value=[(0, 0, 0, "", ("2000::1", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    send = AsyncMock()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return send


def _reply(body: object, *, more: bool = False) -> httpx.Response:
    headers = (
        {"Link": '<https://api.github.com/repositories/50/issues?page=2>; rel="next"'}
        if more
        else {}
    )
    return httpx.Response(200, json=body, headers=headers)


def _series(
    checks: list[Data],
    statuses: list[Data],
    *,
    head: str = SHA,
    state: str = "pending",
    checks_total: int | None = None,
    status_sha: str = SHA,
) -> list[httpx.Response]:
    return [
        _reply(PR),
        _reply(
            {
                "total_count": checks_total
                if checks_total is not None
                else len(checks),
                "check_runs": checks,
            }
        ),
        _reply(
            {
                "sha": status_sha,
                "state": state,
                "total_count": len(statuses),
                "statuses": statuses,
            }
        ),
        _reply(PR | {"head": {"sha": head}}),
    ]


async def test_implicit_repo_and_bad_arguments_never_start_a_request(
    transport: AsyncMock,
) -> None:
    gh = GitHub([REPO])
    for repo in (
        "demo/other",
        "https://github.com/demo/desk",
        "demo/..",
        "demo/desk?view=1",
        "demo/folder/name",
    ):
        with pytest.raises(GitHubError):
            await gh.read(repo, "pulls")
    for kind, number, size in (
        ("issue", 0, 5),
        ("pull", True, 5),
        ("checks", -1, 5),
        ("merge", 7, 5),
        ("issues", 0, 101),
    ):
        with pytest.raises(GitHubError):
            await gh.read(REPO, kind, number, size)
    transport.assert_not_awaited()


async def test_public_get_is_bounded_and_never_follows_a_transfer(
    transport: AsyncMock,
) -> None:
    gh = GitHub(["Demo/Desk"])
    transport.side_effect = [
        _reply(
            PR
            | {"user": {"login": "owner", "metadata": "not needed"}, "body": "a" * 5000}
        ),
        httpx.Response(
            301,
            headers={
                "Location": "https://api.github.com/repos/elsewhere/project/pulls/7"
            },
        ),
    ]
    result = await gh.read(REPO, "pull", 7)
    assert (
        result["head_sha"] == SHA
        and result["author"] == "owner"
        and "user" not in result
    )
    assert result["body_truncated"] and len(result["body"]) < 5000
    with pytest.raises(GitHubError, match="地址"):
        await gh.read(REPO, "pull", 7)
    assert transport.await_count == 2
    for call in transport.await_args_list:
        req = call.args[0]
        assert req.method == "GET" and req.url.scheme == "https"
        assert req.headers["host"] == req.extensions["sni_hostname"] == "api.github.com"
        assert "authorization" not in req.headers and "cookie" not in req.headers
        assert req.url.path == "/repos/demo/desk/pulls/7"


async def test_empty_filtered_page_is_not_the_whole_issue_list(
    transport: AsyncMock,
) -> None:
    gh = GitHub([REPO])
    issue = {
        "number": 3,
        "html_url": "https://github.com/demo/desk/issues/3",
        "title": "票价更新",
    }
    release = {
        "tag_name": "v1",
        "html_url": "https://github.com/demo/desk/releases/tag/v1",
        "author": {"login": "owner"},
    }
    transport.side_effect = [
        _reply([PR | {"pull_request": {}}], more=True),
        _reply([issue]),
        _reply(issue),
        _reply([PR]),
        _reply([release]),
    ]
    page = await gh.read(REPO, "issues")
    assert not page["items"] and page["next_page"] == 2 and page["incomplete"]
    second = await gh.read(REPO, "issues", page=page["next_page"])
    assert second["items"][0]["number"] == 3 and second["next_page"] is None
    assert (await gh.read(REPO, "issue", 3))["title"] == "票价更新"
    assert (await gh.read(REPO, "pulls"))["items"][0]["is_pull"]
    assert (await gh.read(REPO, "releases"))["items"][0]["author"] == "owner"
    assert "state" not in transport.await_args_list[-1].args[0].url.params


@pytest.mark.parametrize(
    ("runs", "statuses", "state", "expected"),
    [
        ([], [], "pending", "unknown"),
        ([CHECK], [], "pending", "passed"),
        ([CHECK | {"conclusion": "skipped"}], [], "pending", "unknown"),
        (
            [CHECK | {"status": "queued", "conclusion": None}],
            [STATUS],
            "success",
            "pending",
        ),
        ([CHECK | {"conclusion": "timed_out"}], [STATUS], "success", "failed"),
        ([CHECK], [STATUS | {"state": "failure"}], "failure", "failed"),
        ([], [STATUS], "success", "passed"),
    ],
)
async def test_checks_cover_both_status_systems(
    transport: AsyncMock,
    runs: list[Data],
    statuses: list[Data],
    state: str,
    expected: str,
) -> None:
    transport.side_effect = _series(runs, statuses, state=state)
    result = await GitHub([REPO]).read(REPO, "checks", 7)
    assert result["ci"] == expected and result["head_sha"] == SHA
    paths = [c.args[0].url.path for c in transport.await_args_list]
    assert paths[0] == paths[-1] == "/repos/demo/desk/pulls/7"
    assert paths[1:3] == [
        f"/repos/demo/desk/commits/{SHA}/{p}" for p in ("check-runs", "status")
    ]


async def test_incomplete_page_cannot_establish_success(transport: AsyncMock) -> None:
    transport.side_effect = _series([CHECK], [], checks_total=2)
    result = await GitHub([REPO]).read(REPO, "checks", 7, 1)
    assert (
        result["incomplete"] and result["ci"] == "unknown" and result["next_page"] == 2
    )


async def test_new_push_or_mixed_revisions_discard_previous_success(
    transport: AsyncMock,
) -> None:
    gh = GitHub([REPO])
    other = "b" * 40
    for replies in (
        _series([CHECK], [], head=other),
        _series([CHECK | {"head_sha": other}], []),
        _series([CHECK], [STATUS], state="success", status_sha=other),
        [_reply(PR | {"head": {"sha": "a" * 41}})],
    ):
        transport.side_effect = replies
        with pytest.raises(GitHubError):
            await gh.read(REPO, "checks", 7)


async def test_comments_do_not_stand_for_a_review_or_current_head(
    transport: AsyncMock,
) -> None:
    comment = {"body": "了解。", "html_url": PR["html_url"] + "#issuecomment-12"}
    review = {
        "state": "COMMENTED",
        "commit_id": "b" * 40,
        "html_url": PR["html_url"] + "#pullrequestreview-13",
    }
    transport.side_effect = [_reply([comment]), _reply([review])]
    gh = GitHub([REPO])
    assert "state" not in (await gh.read(REPO, "comments", 7))["items"][0]
    item = (await gh.read(REPO, "reviews", 7))["items"][0]
    assert item["state"] == "COMMENTED" and item["commit_id"] != SHA
    assert transport.await_args_list[0].args[0].url.path.endswith("/issues/7/comments")
    assert transport.await_args_list[1].args[0].url.path.endswith("/pulls/7/reviews")


async def test_malformed_response_and_rate_limit_are_errors_not_empty_results(
    transport: AsyncMock,
) -> None:
    gh = GitHub([REPO])
    for bad in (
        _reply({"message": "unexpected"}),
        _reply([PR | {"html_url": "https://github.com/other/desk/pull/7"}]),
        httpx.Response(200, html="<p>not an API response</p>"),
        httpx.Response(
            403, headers={"X-RateLimit-Remaining": "0"}, text="not part of the error"
        ),
    ):
        transport.return_value = bad
        with pytest.raises(GitHubError) as caught:
            await gh.read(REPO, "pulls")
        assert "not part" not in str(caught.value)
    assert "限制" in str(caught.value)


async def test_builtin_mcp_resolves_only_the_selected_source(
    transport: AsyncMock, tmp_path: Path
) -> None:
    from mcp import Client

    from dqx.app.pages import instruments
    from dqx.hands.mcp import MCP, public_name
    from dqx.runtime.types import Replay, ToolCall

    desk = instruments.build(
        [
            {"type": "space", "name": "私人手帐"},
            {"type": "url", "address": "https://github.com/demo/desk"},
            {"type": "url", "address": PR["html_url"]},
        ]
    )
    transport.side_effect = _series([CHECK], [])
    async with Client(desk) as client:
        tools = MCP(
            client, {"name": "desk", "replay": {"github_read": "safe"}}, tmp_path
        )
        await tools.discover()
        name = public_name("desk", "github_read")
        for index in (1, 2, 3):
            result = await tools.start(
                ToolCall(
                    str(index),
                    "t",
                    "c",
                    name,
                    {"index": index, "kind": "checks"},
                    Replay.SAFE,
                )
            )
            if index < 3:
                transport.assert_not_awaited()
            else:
                assert not result.is_error
                assert SHA in result.content and "passed" in result.content
    assert transport.await_count == 4
