"""Offline arithmetic control and paired raw/extracted job inputs. No model calls."""

import json
from pathlib import Path
from typing import Any

type Data = dict[str, Any]

CASES = Path(__file__).with_name("job_fit_cases")


def _read(name: str) -> Data:
    return json.loads((CASES / f"{name}.json").read_text(encoding="utf-8"))


def inputs(profile: str, *, extracted: bool) -> Data:
    """Supply the same roles either as JD text or as independently marked rows."""
    source = _read("source")
    jobs = source["jobs"]
    if extracted:
        labels = _read("extracted")
        matches = labels["matches"][profile]
        for job in jobs:
            job.pop("jd")
            job["requirements"] = [
                row | (matches[row["code"]] if "code" in row else {})
                for row in labels["requirements"][job["id"]]
            ]
    return {
        "jobs": jobs,
        "profile": source["profiles"][profile],
        "codebook": source["codebook"],
    }


def summary(report: Data) -> Data:
    return {
        "ranked": [[job["id"], job["score"]] for job in report["ranked"]],
        "review": sorted(job["id"] for job in report["review"]),
        "excluded": sorted(job["id"] for job in report["excluded"]),
    }


def main() -> None:
    from dqx.app.job_fit import rank_jobs

    for profile, expected in _read("expected").items():
        marked = inputs(profile, extracted=True)
        raw = inputs(profile, extracted=False)
        for job, original in zip(marked["jobs"], raw["jobs"], strict=True):
            for row in job["requirements"]:
                if row["quote"] not in original["jd"]:
                    raise ValueError(f"{job['id']} quote missing from source")
        report = rank_jobs(**marked)
        actual = summary(report)
        print(profile, json.dumps(actual, ensure_ascii=False))
        if actual != expected or len(report["duplicates"]) != 1:
            raise SystemExit(f"{profile} failed, expected {expected} and one duplicate")


if __name__ == "__main__":
    main()
