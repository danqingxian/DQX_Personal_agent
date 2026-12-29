"""Read public GitHub links without looking for a user's GitHub credentials."""

import asyncio
import json
import re
from dataclasses import replace
from typing import Any
from urllib.parse import quote

import httpx

from .common import Snapshot, SourceError, excerpt
from .formats import PageText, entries, feed
from .network import read

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]+")
_BAD_DATA = "GitHub 返回的信息不完整，暂时无法核实，请稍后重试。"


async def _repository(client: httpx.AsyncClient, repo: str) -> Snapshot:
    # Reading the README at the commit we just observed prevents mixing revisions.
    source = await read(client, f"https://github.com/{repo}/commits.atom")
    # A repository that moved answers from its new address, and its links carry that one.
    where = re.match(r"https://github\.com/([^/]+/[^/]+)/commits", source.url)
    if not where or not REPO.fullmatch(where[1]):
        raise SourceError(_BAD_DATA)
    repo = where[1]
    home = "https://github.com/" + repo
    _, recent = await asyncio.to_thread(entries, source)
    head = re.fullmatch(
        re.escape(home) + r"/commit/([a-f0-9]{40}(?:[a-f0-9]{24})?)",
        recent[0].link,
        re.IGNORECASE,
    )
    if not head:
        raise SourceError(_BAD_DATA)
    revision = f"{home}/tree/{head[1]}"
    response = await read(client, revision)
    if response.url.lower() != revision.lower() or response.media != "text/html":
        raise SourceError(_BAD_DATA)
    body = await asyncio.to_thread(PageText(readme=True).parse, response.text)
    notes = [f"GitHub · {repo}", "默认分支近期提交（最多 5 条）"]
    notes.extend(f"{item.heading}\n{item.link}" for item in recent[:5])
    notes.extend(
        [f"README · {revision}#readme", body or "未在这个版本的仓库首页读到 README。"]
    )
    return excerpt("github", repo, "\n".join(notes), home, truncated=not body)


def _detail(repo: str, route: str, data: dict[str, Any], link: str) -> Snapshot:
    home = f"https://github.com/{repo}"
    if not isinstance(data["html_url"], str) or not data["html_url"].lower().startswith(
        home.lower() + "/"
    ):
        raise SourceError(_BAD_DATA)
    if route.startswith("releases/"):
        tag = data["tag_name"]
        if route != "releases/latest" and tag != route.removeprefix("releases/tag/"):
            raise SourceError(_BAD_DATA)
        title = f"{repo} · {tag}"
        summary = [
            title,
            data.get("name") or "",
            data["published_at"],
            "预发布" if data["prerelease"] else "正式发布",
        ]
    else:
        if str(data["number"]) != route.split("/")[1]:
            raise SourceError(_BAD_DATA)
        state = data["state"]
        title = f"{repo} #{data['number']} · {data['title']}"
        summary = [
            title,
            f"状态 {state} · 更新 {data['updated_at']} · 讨论 {data['comments']}",
        ]
        if route.startswith("pull/"):
            sha = data["head"]["sha"]
            if not re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", sha):
                raise SourceError(_BAD_DATA)
            summary.append(f"PR 最新提交 {sha} · 目标分支 {data['base']['ref']}")
            if data.get("merged_at"):
                summary.append("已合并 " + data["merged_at"])
            elif data.get("draft"):
                summary.append("草稿")
        elif data.get("state_reason"):
            summary.append(data["state_reason"])
    summary.extend([data["html_url"], data.get("body") or ""])
    return excerpt("github", title, "\n".join(filter(None, summary)), link)


async def github(client: httpx.AsyncClient, url: httpx.URL) -> Snapshot | None:
    if url.host not in {"github.com", "www.github.com"}:
        return None
    parts = url.path.strip("/").split("/", 2)
    repo = "/".join(parts[:2]).removesuffix(".git")
    if not REPO.fullmatch(repo) or repo.split("/")[1] in {".", ".."}:
        return None
    route = parts[2] if len(parts) == 3 else ""
    home = f"https://github.com/{repo}"
    if not route:
        return await _repository(client, repo)
    if route == "releases" and not url.query:
        releases = await asyncio.to_thread(
            feed, await read(client, home + "/releases.atom")
        )
        return replace(releases, kind="github", url=home + "/releases")
    if re.fullmatch(r"(?:issues|pull)/[1-9][0-9]{0,9}", route):
        endpoint = route.replace("pull/", "pulls/")
    elif route == "releases/latest":
        endpoint = route
    elif route.startswith("releases/tag/"):
        endpoint = "releases/tags/" + quote(
            route.removeprefix("releases/tag/"), safe=""
        )
    else:
        return None
    response = await read(client, f"https://api.github.com/repos/{repo}/{endpoint}")
    try:
        data = json.loads(response.text)
        return _detail(repo, route, data, home + "/" + route)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise SourceError(_BAD_DATA) from None
