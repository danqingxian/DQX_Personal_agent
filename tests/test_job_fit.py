import json
from pathlib import Path
from typing import Any

import pytest

from dqx.app.job_fit import JobFit, rank_jobs
from dqx.hands.workspace import PAGE_SIZE
from dqx.harness.executor import Registry
from dqx.runtime.types import Replay, ToolCall

type Data = dict[str, Any]

PROFILE = "2027 届本科生\nPY 有证据 写过 Python 服务\nDB 部分 试过查询\nCI 有证据 接入自动化测试\nUX 部分 画过草图"
CODES = "PY Python\nDB 数据库\nCI 自动化测试\nUX 设计\nTS 前端\nUI 组件"
PY = {
    "quote": "熟悉 Python",
    "kind": "must",
    "code": "PY",
    "level": "full",
    "evidence": "写过 Python 服务",
}
DB = {
    "quote": "会优化查询",
    "kind": "must",
    "code": "DB",
    "level": "partial",
    "evidence": "试过查询",
}
CI = {
    "quote": "自动化测试",
    "kind": "bonus",
    "code": "CI",
    "level": "full",
    "evidence": "接入自动化测试",
}
TS = {"quote": "会写前端", "kind": "bonus", "code": "TS", "level": "none"}
UI = {"quote": "会做组件", "kind": "bonus", "code": "UI", "level": "none"}
YEAR = {"quote": "仅限 2026 届", "kind": "hard", "level": "none"}


def role(key: str, *rows: Data) -> Data:
    return {"id": key, "company": "甲", "title": "研发", "requirements": list(rows)}


def rank(*jobs: Data) -> Data:
    return rank_jobs(list(jobs), profile=PROFILE, codebook=CODES)


def test_rank_before_rounding_and_recompute_one_role_without_previous_scores() -> None:
    ux = {
        "quote": "设计",
        "kind": "bonus",
        "code": "UX",
        "level": "partial",
        "evidence": "画过草图",
    }
    backend = role("backend", PY, DB, CI, TS, UI)
    platform = role("platform", PY, DB, CI | {"kind": "must"}, ux, TS, UI)
    no_bonus = role("data", PY, DB, {"kind": "other", "quote": "善沟通"})
    jobs = rank(backend, platform, no_bonus, role("web", TS | {"kind": "must"}))[
        "ranked"
    ]
    # 63 1/3 beats 62 1/2. Rounding halves to even or sorting display scores loses this.
    assert [(job["id"], job["score"]) for job in jobs] == [
        ("data", 75),
        ("platform", 63),
        ("backend", 63),
        ("web", 0),
    ]
    assert jobs[0]["weights"] == [100, 0] and jobs[0]["bonus"] is None
    assert jobs[2]["must"] == "1.5/2" and jobs[2]["bonus"] == "1/3"
    assert jobs[2]["profile_lines"] == [2, 3, 4, None, None]
    assert rank(backend)["ranked"] == [jobs[2]]


def test_hard_conditions_need_evidence_even_to_exclude_someone() -> None:
    result = rank(
        role("closed", PY, YEAR | {"evidence": "2027 届本科生"}),
        role("rumor", PY, YEAR),
        role("pending", PY, YEAR | {"level": "unknown"}),
        role("unproven", PY, YEAR | {"level": "full"}),
        role(
            "eligible",
            PY,
            {
                "quote": "仅限 2027 届",
                "kind": "hard",
                "level": "full",
                "evidence": "2027 届本科生",
            },
        ),
    )
    assert [job["id"] for job in result["ranked"]] == ["eligible"]
    assert [job["id"] for job in result["excluded"]] == ["closed"]
    assert result["excluded"][0]["reasons"] == ["仅限 2026 届"]
    assert [job["id"] for job in result["review"]] == ["rumor", "pending", "unproven"]
    assert all("score" not in job for job in result["excluded"] + result["review"])


def test_unscorable_or_unverified_roles_cannot_inflate_the_list() -> None:
    result = rank(
        role("no requirements"),
        role("bonus only", CI),
        role("unknown", PY | {"level": "unknown"}),
        role("invented evidence", PY | {"evidence": "精通 Python 服务"}),
        role(
            "missing citation",
            PY,
            {"quote": "做过设计", "kind": "bonus", "code": "UX", "level": "partial"},
        ),
        role("prefix of code", PY | {"code": "P"}),
    )
    assert len(result["review"]) == 6
    assert all(job["reasons"] and "score" not in job for job in result["review"])
    assert result["ranked"] == result["excluded"] == []


def test_same_title_does_not_prove_identity_and_spa_links_keep_route() -> None:
    first = role("10", PY) | {"url": "https://jobs.example/#/10"}
    other = role("11", PY) | {"url": "https://jobs.example/#/11"}
    link_only = {k: v for k, v in first.items() if k != "id"}
    result = rank(
        role("10", PY), first, link_only, other, role("10", PY) | {"company": "乙"}
    )
    assert [(j["company"], j["id"]) for j in result["ranked"]] == [
        ("甲", "10"),
        ("甲", "11"),
        ("乙", "10"),
    ]
    assert result["ranked"][0]["url"] == first["url"]
    assert result["duplicates"] == [
        {"index": 1, "same_as": 0},
        {"index": 2, "same_as": 0},
    ]
    with pytest.raises(ValueError, match="冲突"):
        rank(first, role("10", PY, DB))


@pytest.mark.parametrize(
    "job",
    [
        {"company": "甲", "title": "研发", "requirements": [PY]},
        role("未写", PY),
        role("id", PY) | {"url": "javascript:void(0)"},
        role("id", PY) | {"url": "https://person:@jobs.example"},
        role("id", PY) | {"score": 100},
        role("id", PY, PY | {"kind": "bonus"}),
        role("id", PY | {"quote": " "}),
        role("id", PY | {"level": 1}),
        role("id", PY | {"kind": "preferred"}),
        role("id", PY, YEAR | {"level": "partial"}),
    ],
)
def test_bad_input_never_yields_an_apparently_valid_score(job: Data) -> None:
    with pytest.raises(ValueError):
        rank(job)


async def test_registry_checks_workspace_citations_beyond_the_first_page(
    tmp_path: Path,
) -> None:
    tools = Registry(JobFit(tmp_path))
    cited = PY | {"evidence": "写过 Python 服务\n支持导出"}
    args: Data = {"jobs": [role("id", cited)]}
    call = ToolCall(
        "exec", "turn", "call", "rank_jobs", args, tools.replay("rank_jobs")
    )
    assert call.replay == Replay.SAFE
    missing = await tools.start(call)
    assert missing.is_error and "jobs/profile.md" in missing.content
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "codebook.md").write_text(CODES)
    profile = "甲" * PAGE_SIZE + "\n项目\n写过 Python 服务\r\n支持导出"
    (jobs / "profile.md").write_bytes(profile.encode())
    report = json.loads((await tools.start(call)).content)
    assert report["ranked"][0]["profile_lines"] == [3]
    (jobs / "profile.md").write_text("档案已删除相关经历")
    assert json.loads((await tools.start(call)).content)["review"]
    args["profile"] = PROFILE
    assert (await tools.start(call)).is_error


def test_unscored_rows_can_carry_placeholders_but_never_claim_evidence() -> None:
    soft = {"quote": "协作顺畅", "kind": "other"}
    tabular = soft | {"code": "-", "level": "-"}
    assert rank(role("a", PY, tabular)) == rank(role("a", PY, soft))
    for row in (
        tabular | {"level": "full"},
        tabular | {"evidence": "写过 Python 服务"},
        PY | {"level": "-"},
    ):
        with pytest.raises(ValueError):
            rank(role("a", row))


def test_a_single_matching_character_cannot_exclude_an_applicant() -> None:
    outcome = rank(role("candidate", PY, YEAR | {"evidence": "生"}))
    assert not outcome["excluded"]
    assert outcome["review"][0]["id"] == "candidate"


async def test_the_finished_list_is_written_by_code_and_never_overwritten(
    tmp_path: Path,
) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "profile.md").write_text(PROFILE)
    (jobs / "codebook.md").write_text(CODES)
    tools = Registry(JobFit(tmp_path))
    args: Data = {"jobs": [role("a|b", PY), role("old", PY, YEAR)]}
    call = ToolCall("exec", "turn", "call", "rank_jobs", args, Replay.SAFE)
    report = json.loads((await tools.start(call)).content)
    sheet = tmp_path / report["file"]
    body = sheet.read_text()
    for place, job in enumerate(report["ranked"], 1):
        assert (
            f"| {place} | {job['company']} | {job['title']} | {job['score']} |" in body
        )
    assert "a\\|b" in body
    for job in report["review"] + report["excluded"]:
        assert all(reason in body for reason in job["reasons"])

    # The owner edits a copy of the facts. A replay must not undo it.
    sheet.write_text("主人改过")
    assert json.loads((await tools.start(call)).content) == report
    assert sheet.read_text() == "主人改过"
    # A different profile is a different list.
    (jobs / "profile.md").write_text(PROFILE + "\n新经历")
    again = json.loads((await tools.start(call)).content)
    assert again["file"] != report["file"]
