"""A bounded, read-only observation journal for a machine that stays awake."""

import argparse
import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path

from . import Snapshot, SourceError, canonical_url, fetch


def extract(sample: Snapshot, keep: list[str]) -> str:
    """Keep matching lines and the supplied time and attribution of weather data."""
    lines = sample.text.splitlines()
    head = 3 if sample.kind == "weather" else 0
    if keep:
        selected = [line for line in lines if any(term in line for term in keep)]
        if not selected:
            raise SourceError("没有找到选定的文字，请核对来源。")
        lines = list(dict.fromkeys([*lines[:head], *selected]))
    text = "\n".join(lines)
    return text[:1200] + (
        "\n[本次为节选]" if sample.truncated or len(text) > 1200 else ""
    )


async def collect(
    url: str, path: Path, keep: list[str], count: int, seconds: int
) -> None:
    # This is a finite run. It never starts a daemon, calls a model, reads an
    # account, or exposes a socket. A user may later bring the file back to DQX.
    with path.open("x", encoding="utf-8") as journal:
        journal.write(f"# 公开来源观测记录\n\n读取地址 {url}\n\n")
        previous = None
        for index in range(count):
            if index:
                await asyncio.sleep(seconds)
            stamp = datetime.now(UTC).isoformat(timespec="seconds")
            try:
                value = extract(await fetch(url), keep)
            except SourceError as exc:
                content = "读取失败，保留上次观测。\n" + str(exc)
            else:
                content = value if value != previous else "与上次成功观测一致。"
                previous = value
            journal.write(f"## {index + 1} / {count} · 读取于 {stamp}\n\n{content}\n\n")
            journal.flush()
            os.fsync(journal.fileno())


def main() -> None:
    parser = argparse.ArgumentParser(
        description="将一段时间内的公开资料变化保存为一个新的 Markdown 文件。"
    )
    parser.add_argument("url")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--contains", action="append", default=[], help="只记录包含任一给定字符串的行"
    )
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--seconds", type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.count <= 10 or not 60 <= args.seconds <= 86400:
        parser.error("可读取 1–10 次，间隔 60–86400 秒。")
    if args.out.suffix.lower() != ".md":
        parser.error("请指定一个新 .md 文件。")
    os.umask(0o077)
    try:
        url = canonical_url(args.url)
        asyncio.run(collect(url, args.out, args.contains, args.count, args.seconds))
    except SourceError as exc:
        parser.error(str(exc))
    except FileExistsError:
        parser.error("输出已存在，请另起文件名。")


if __name__ == "__main__":
    main()
