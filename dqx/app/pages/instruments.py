"""The agent receives numbered capabilities scoped to one question, never paths."""

import json
import re
from decimal import Decimal, DecimalException
from urllib.parse import urlsplit

from mcp.server import MCPServer

from dqx.app.sources import public_github as gh

from .compose import Data

NAMES = {
    "read_source": "读原文",
    "find_lines": "找依据",
    "calculate": "核算",
    "shift_time": "推算时间",
    "github_read": "读 GitHub",
}


def repository(s: Data) -> tuple[str, int] | None:
    if s["type"] != "url":
        return None
    url = urlsplit(s["address"])
    parts = url.path.strip("/").split("/")
    if url.hostname not in ("github.com", "www.github.com") or len(parts) < 2:
        return None
    try:
        repo = gh.repository("/".join(parts[:2]))
    except gh.GitHubError:
        return None
    issue = (
        int(parts[3])
        if len(parts) >= 4
        and parts[2] in ("pull", "issues")
        and re.fullmatch(r"[1-9][0-9]{0,9}", parts[3])
        else 0
    )
    return (repo, issue)


def calculate(op: str, numbers: list[str]) -> str:
    """Use finite decimal inputs so currency operations never silently use floats."""
    if not 2 <= len(numbers) <= 24 or not all(
        re.fullmatch(r"-?[0-9]{1,12}(\.[0-9]{1,6})?", n) for n in numbers
    ):
        return "请输入 2 至 24 个十进制数，最多 12 位整数和 6 位小数。"
    result = Decimal(numbers[0])
    try:
        for raw in numbers[1:]:
            n = Decimal(raw)
            match op:
                case "add":
                    result += n
                case "subtract":
                    result -= n
                case "multiply":
                    result *= n
                case "divide":
                    result /= n
                case _:
                    return "运算只支持 add、subtract、multiply、divide。"
            if abs(result) > Decimal("1e24"):
                return "超出计算范围，请拆开算。"
    except DecimalException:
        return "无法完成计算，请检查除数。"
    return format(result, "f")


def shift_time(start: str, minutes: list[int]) -> str:
    """Local wall clock arithmetic with an explicit day offset, never decimal HHMM."""
    if not re.fullmatch(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", start):
        return "请输入 24 小时制的起点，例如 19:15。"
    if not 1 <= len(minutes) <= 24 or any(
        type(m) is not int or abs(m) > 10080 for m in minutes
    ):
        return "请按先后填写 1 至 24 段整数分钟，每段不超过一周。"
    h, m = map(int, start.split(":"))
    days, total = divmod(h * 60 + m + sum(minutes), 1440)
    hour, minute = divmod(total, 60)
    terms = "".join(f" {'+' if n >= 0 else '−'} {abs(n)} 分钟" for n in minutes)
    offset = {0: "", 1: "次日 ", -1: "前一天 "}.get(days, f"第 {days:+d} 天 ")
    return f"{start}{terms} = {offset}{hour:02d}:{minute:02d}"


def build(sources: list[Data]) -> MCPServer:
    server = MCPServer("DQX Desk")

    def source(index: int) -> Data:
        if not 1 <= index <= len(sources):
            raise ValueError("本次没有授权这个编号。")
        return sources[index - 1]

    @server.tool(
        structured_output=False,
        description="按本次材料编号（1 起）读取正文和来源，每次最多 4500 字。offset 从 0 起。",
    )
    def read_source(index: int, offset: int = 0) -> str:
        data = source(index)
        if not 0 <= offset <= len(data["text"]):
            return "起始位置不在原文里。"
        end = offset + 4500
        text = data["text"][offset:end]
        continuation = (
            f"续读 offset={end}"
            if end < len(data["text"])
            else "材料被截断"
            if data["truncated"]
            else "结束"
        )
        return f"{index} · {data['name'][:180]} · {continuation}\n{text}"

    @server.tool(
        structured_output=False,
        description="在这次授权的全部材料中查找一个连续词，返回材料编号、行数与原文片段。",
    )
    def find_lines(keyword: str) -> str:
        needle = keyword.strip().casefold()
        if not 1 <= len(needle) <= 120:
            return "请用一至一百二十个字查找。"
        hits = []
        for i, s in enumerate(sources, 1):
            for j, line in enumerate(s["text"].splitlines(), 1):
                start = line.casefold().find(needle)
                if start < 0:
                    continue
                hits.append(
                    f"材料{i} 第{j}行 " + line[max(0, start - 110) : start + 210]
                )
                if len(hits) >= 12:
                    return "\n".join(hits) + "\n只显示前十二处。"
        return "\n".join(hits) or "没找到原文。"

    server.tool(
        structured_output=False,
        description='十进制核算。op 是 add / subtract / multiply / divide，numbers 为数字字符串数组，如 ["128.30","3"]，按顺序运算。',
    )(calculate)

    server.tool(
        structured_output=False,
        description='本地钟面时间加减。start 为 "19:15"，minutes 为路程或等候分钟数组 [45,65]，可负。按 24 小时一天，不用于时区或夏令时切换。',
    )(shift_time)

    @server.tool(
        structured_output=False,
        description=gh.GUIDANCE,
    )
    async def github_read(index: int, kind: str) -> str:
        scope = repository(source(index))
        if not scope:
            return "这个编号没有公开 GitHub 连接。"
        repo, number = scope
        if kind not in ("releases", "issues", "pulls") and (
            not number or kind not in ("pull", "issue", "checks", "reviews", "comments")
        ):
            return "请用该仓库或具体的 PR、议题链接对应的查询。"
        try:
            data = await gh.GitHub([repo]).read(repo, kind, number, per_page=5)
        except gh.GitHubError as exc:
            return str(exc) + "不能据此判定状态。"
        raw = json.dumps(data, ensure_ascii=False)
        return raw[:5200] + (
            "…仅显示开头，不能推断所有记录。" if len(raw) > 5200 else ""
        )

    return server
