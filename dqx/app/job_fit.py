"""Recompute a batch from explicit judgments, without fetching or trusting the JD."""

import asyncio
import hashlib
import json
import re
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dqx.hands.workspace import PAGE_SIZE, read, write
from dqx.runtime.types import ToolCall, ToolOutcome

from .commands import LocalTools, definition

type Data = dict[str, Any]

_POINTS = {"full": 2, "partial": 1, "none": 0}
_KINDS = ["must", "bonus", "hard", "other"]
_LEVELS = [*_POINTS, "unknown"]
_IDENTITY = ("company", "title", "id", "url")
_TEXT = {"type": "string"}
_REQUIREMENT = {
    "type": "object",
    "required": ["quote", "kind"],
    "properties": {
        "quote": _TEXT,
        "kind": {"type": "string", "enum": _KINDS},
        "code": _TEXT,
        "level": {"type": "string", "enum": [*_LEVELS, "-"]},
        "evidence": _TEXT,
    },
    "additionalProperties": False,
}


def _definition() -> Data:
    tool = definition(
        "rank_jobs",
        "按岗位原句 quote 批量算分排序。每岗给 id 或 url。must/bonus 需编码表 code 和 level；"
        "full、partial 及硬条件 hard 的满足 full、明确不符 none 都需 profile.md 证据原文 evidence，硬条件摘完整短语，不能只填单字。"
        "无证据用 none，待核用 unknown。other 不参与评分，只给 quote 和 kind，code、level 可省略或用 - 表示不适用。不要传分数。",
        {"jobs": "array"},
        "jobs",
        powers=[],
    )
    tool["input_schema"]["properties"]["jobs"]["items"] = {
        "type": "object",
        "properties": {
            **dict.fromkeys(_IDENTITY, _TEXT),
            "requirements": {"type": "array", "items": _REQUIREMENT},
        },
        "required": ["company", "title", "requirements"],
        "additionalProperties": False,
    }
    return tool


def _fields(data: Data, path: str) -> None:
    for name, value in data.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{path}.{name} 应为非空字符串，无此字段请省略")


def _keys(identity: Data, path: str) -> list[tuple[str, ...]]:
    _fields(identity, path)
    if not {"company", "title"} <= identity.keys() <= set(_IDENTITY):
        raise ValueError(f"{path} 只接受 company、title、id、url 和 requirements")
    keys = []
    if "id" in identity:
        if identity["id"].strip() == "未写":
            raise ValueError(f"{path} 编号未写时，请省略 id 并提供详情链接 url")
        keys.append((identity["company"].strip().casefold(), identity["id"].strip()))
    if "url" in identity:
        url = identity["url"]
        parts = urlsplit(url)
        if (
            parts.scheme not in {"https", "http"}
            or not parts.hostname
            or parts.username is not None
            or re.search(r"[\s\\\x00-\x1f]", url)
        ):
            raise ValueError(f"{path}.url 需要不带账号的 HTTP(S) 岗位原链接")
        # Fragment and query often identify distinct roles on single-page sites.
        keys.append(
            (
                parts.scheme,
                parts.hostname,
                str(parts.port),
                parts.path or "/",
                parts.query,
                parts.fragment,
            )
        )
    if not keys:
        raise ValueError(f"{path} 需要真实岗位编号 id 或详情链接 url")
    return keys


def _assess(
    rows: list[Data], path: str, profile: str, codebook: str
) -> tuple[str, Data, Fraction]:
    points: dict[str, list[int]] = {"must": [], "bonus": []}
    citations: list[int | None] = []
    review, excluded = [], []
    quotes: set[str] = set()
    for i, row in enumerate(rows):
        field = f"{path}.requirements[{i}]"
        if not isinstance(row, dict) or row.keys() - _REQUIREMENT["properties"].keys():
            raise ValueError(f"{field} 只接受 quote、kind、code、level、evidence")
        _fields(row, field)
        quote, kind, level = (
            row.get("quote", "").strip(),
            row.get("kind"),
            row.get("level"),
        )
        if not quote or kind not in _KINDS or quote in quotes:
            raise ValueError(f"{field} 需要不重复的 JD 原句 quote 和 kind {_KINDS}")
        quotes.add(quote)
        if kind == "other":
            if (
                row.get("code", "-") != "-"
                or level not in (None, "-")
                or "evidence" in row
            ):
                raise ValueError(f"{field} other 不参与计分，无需编码、等级或档案证据")
            citations.append(None)
            continue
        if level not in _LEVELS or (kind == "hard" and level == "partial"):
            raise ValueError(f"{field} 需要 level {_LEVELS}，hard 不能是 partial")
        code, evidence = row.get("code"), row.get("evidence")
        if kind in points and (
            not code
            or not re.search(rf"(?<![\w-]){re.escape(code)}(?![\w-])", codebook)
        ):
            review.append(f"编码待核：{quote}")
        offset = profile.find(evidence.replace("\r\n", "\n")) if evidence else -1
        if kind == "hard" and evidence and len(evidence.strip()) == 1:
            # A single character embedded in a longer word cannot establish
            # eligibility, let alone exclude someone from the list.
            offset = -1
        citation = profile.count("\n", 0, offset) + 1 if offset >= 0 else None
        citations.append(citation)
        if level == "unknown":
            review.append(f"待核实：{quote}")
        elif not citation and (evidence or level != "none" or kind == "hard"):
            review.append(f"缺少档案证据原文：{quote}")
        elif kind == "hard":
            if level == "none":
                excluded.append(quote)
        else:
            points[kind].append(_POINTS[level])

    detail = {"profile_lines": citations}
    if excluded:
        return "excluded", detail | {"reasons": excluded}, Fraction()
    must, bonus = points["must"], points["bonus"]
    if not must:
        review.append("没有可判断的必须项")
    if review:
        return "review", detail | {"reasons": review}, Fraction()

    # Half-points are integers. Round once, after weighting; sort the exact totals.
    score = Fraction(sum(must), 2 * len(must)) * (70 if bonus else 100)
    if bonus:
        score += Fraction(sum(bonus) * 30, 2 * len(bonus))
    return (
        "ranked",
        detail
        | {
            "must": f"{sum(must) / 2:g}/{len(must)}",
            "bonus": f"{sum(bonus) / 2:g}/{len(bonus)}" if bonus else None,
            "weights": [70, 30] if bonus else [100, 0],
            "score": int(score + Fraction(1, 2)),
        },
        score,
    )


def rank_jobs(jobs: list[Data], *, profile: str, codebook: str) -> Data:
    """Rank assessed roles by unrounded fit. Keep unresolved eligibility out of the list."""
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("jobs 需要一批岗位")
    if not profile.strip() or not codebook.strip():
        raise ValueError("请先准备非空的 jobs/profile.md 和 jobs/codebook.md")
    profile = profile.replace("\r\n", "\n")
    result: Data = {"ranked": [], "review": [], "excluded": [], "duplicates": []}
    seen: dict[tuple[str, ...], int] = {}
    unique: dict[int, Data] = {}
    ranked: list[tuple[Fraction, Data]] = []
    for i, job in enumerate(jobs):
        path = f"jobs[{i}]"
        if not isinstance(job, dict) or not isinstance(job.get("requirements"), list):
            raise TypeError(f"{path} 需要 requirements 数组")
        identity = {key: value for key, value in job.items() if key != "requirements"}
        keys = _keys(identity, path)
        previous = {seen[key] for key in keys if key in seen}
        if previous:
            first = min(previous)
            if len(previous) > 1 or job["requirements"] != jobs[first]["requirements"]:
                raise ValueError(
                    f"{path} 和 jobs[{first}] 的身份或条目冲突，请先核对再排序"
                )
            # A later source can supply a missing detail link or requisition ID.
            for name in ("id", "url"):
                if name in identity:
                    unique[first].setdefault(name, identity[name])
            result["duplicates"].append({"index": i, "same_as": first})
        else:
            first = i
            group, detail, score = _assess(job["requirements"], path, profile, codebook)
            unique[i] = identity | detail
            if group == "ranked":
                ranked.append((score, unique[i]))
            else:
                result[group].append(unique[i])
        seen.update(dict.fromkeys(keys, first))
    result["ranked"] = [job for _, job in sorted(ranked, key=lambda pair: -pair[0])]
    result["scope"] = (
        "按未舍入分降序，同分按输入顺序，显示整数四舍五入。无加分项只算必须项。"
        "profile_lines 按条目列出档案引文首次出现的起始行，从 1 起。仅核对编码、引文存在和算术，"
        "未核实岗位身份、JD 原文、证据含义及等级。"
    )
    return result


def _document(workspace: Path, name: str) -> str:
    pages = []
    while True:
        try:
            page = read(workspace, name, len(pages) * PAGE_SIZE)
        except (OSError, ValueError) as exc:
            raise ValueError(f"请先准备可读取的 {name}") from exc
        pages.append(page[:PAGE_SIZE])
        if len(page) <= PAGE_SIZE:
            return "".join(pages)


def _cell(value: object) -> str:
    return re.sub(r"\s+", " ", str(value)).replace("\\", "\\\\").replace("|", "\\|")


def _sheet(report: Data, basis: str) -> str:
    """The deliverable itself, so no score has to be typed out again."""
    lines = [
        "# 岗位榜单",
        "",
        f"依据版本 {basis}。档案、编码表或岗位条目一变，就是另一个文件。",
        "",
        "| 名次 | 公司 | 岗位 | 匹配分 | 必须项 | 加分项 | 编号或链接 |",
        "| ---: | --- | --- | ---: | --- | --- | --- |",
    ]
    for i, job in enumerate(report["ranked"], 1):
        row = [i, job["company"], job["title"], job["score"], job["must"]]
        row += [job["bonus"] or "无", job.get("id") or job.get("url", "")]
        lines.append("| " + " | ".join(map(_cell, row)) + " |")
    for group, name in (("review", "待核"), ("excluded", "硬性不符")):
        if report[group]:
            lines += ["", f"## {name}", ""]
            for job in report[group]:
                key = job.get("id") or job.get("url", "")
                reasons = "；".join(job["reasons"])
                lines.append(
                    _cell(f"- {job['company']} {job['title']}（{key}）：{reasons}")
                )
    return "\n".join(lines) + "\n"


class JobFit(LocalTools):
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.definitions = [_definition()]

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.arguments.keys() != {"jobs"}:
            return ToolOutcome("只需 jobs，档案和编码表从工作区读", True)
        jobs = call.arguments["jobs"]
        try:
            profile, codebook = [
                await asyncio.to_thread(_document, self.workspace, f"jobs/{name}.md")
                for name in ("profile", "codebook")
            ]
            report = rank_jobs(jobs, profile=profile, codebook=codebook)
            # Named after its inputs: a replay writes the same file, and a new
            # profile never overwrites a list the owner may have edited.
            source = json.dumps([jobs, profile, codebook], ensure_ascii=False)
            basis = hashlib.sha256(source.encode()).hexdigest()[:8]
            name = f"jobs/rank-{basis}.md"
            if not (self.workspace / name).exists():
                await asyncio.to_thread(
                    write, self.workspace, name, _sheet(report, basis)
                )
            report["file"] = name
        except (OSError, TypeError, ValueError) as exc:
            return ToolOutcome(str(exc), True)
        return ToolOutcome(
            json.dumps(report, ensure_ascii=False, separators=(",", ":"))
        )
