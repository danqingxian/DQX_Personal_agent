"""Carry exact calculations across the chat/document boundary without inventing receipts."""

import json
import re
from hashlib import sha256

from .compose import Data, InvalidPage

_TIME = re.compile(r"(?<!\d)([0-2]?[0-9])[:：]([0-5]\d)(?!\d)")
_DONE = re.compile(
    r"(?<![否未如若没])已(?:经)?(?:提前|成功|经由|替你|帮你|为你|完成)?"
    r"(?:(?:向|与|和|给)[^。！？,，\n]{1,14}?)?"
    r"(?:联系(?:过|了)?|发出|发送|付款|支付|订好|订妥|订下|预[订定约]|办妥|下单|购票|购买|寄出|转账|提交订单|报名成功)"
    r"|予約(?:済み|しました|が完了)|(?:we|i) (?:have |already )?(?:booked|contacted|paid|sent)\b",
    re.IGNORECASE,
)


def basis(sources: list[Data]) -> str:
    pairs = [(s["id"], s["digest"]) for s in sources]
    return sha256(json.dumps(pairs).encode()).hexdigest()


def display(page: Data, sources: list[Data]) -> Data:
    """Appending a note keeps prior arithmetic visible, never eligible for new work."""
    if not page.get("checks"):
        return {}
    # A project can have at most eight sources. Match the precise original prefix,
    # never treat a removed or refreshed input as part of this receipt.
    for n in range(len(sources), -1, -1):
        if page.get("basis") == basis(sources[:n]):
            return {"checks": page["checks"], "extraSources": len(sources) - n}
    return {}


def recent(history: list[Data], sources: list[Data]) -> list[str]:
    """Only use actual tool returns against the same version of every source."""
    signature = basis(sources)
    found: list[str] = []
    for entry in reversed(history):
        if entry.get("kind") == "tool" and entry.get("basis") == signature:
            line = entry["text"]
            if line not in found:
                found.append(line)
    return list(reversed(found[:12]))


def _times(text: str) -> set[str]:
    return {f"{int(h):02d}:{m}" for h, m in _TIME.findall(text)}


def evidence(state: Data, sources: list[Data]) -> str:
    return "\n".join([state["goal"], *(s["text"] for s in sources)])


def unsupported(text: str, raw: str) -> str:
    for claim in _DONE.finditer(text):
        prefix = text[max(0, claim.start() - 8) : claim.start()]
        if re.search(
            "并非|不等于|如已|不代表|确认是否|不表示|假设|尚不能说|不要|不能说", prefix
        ):
            continue
        if claim.group() not in raw:
            return claim.group()
    return ""


def _amount_type(row: Data) -> set[str]:
    if "amount" not in row:
        return set()
    number = re.escape(str(row["amount"]).removesuffix(".0"))
    number = rf"(?<![\d.]){number}(?:\.0+)?(?![\d.])"
    content = " ".join([row["text"], row["tag"]]).replace(",", "").replace(" ", "")
    types = set()
    if re.search(
        rf"(?:每人|人均|每位|每间|每份|单价|每本)[约为共需花:：¥￥]*{number}|{number}元?[/／](?:人|位|晚|间|份|本)",
        content,
    ):
        types.add("单价")
    if re.search(
        rf"(?:共计?|总价|合计|整车|全车|总计|全程|总费用|包车)[为约需:：¥￥]*{number}|{number}元?[/／](?:车|团)",
        content,
    ):
        types.add("总价")
    return types


def verify(doc: Data, state: Data, sources: list[Data], lines: list[str]) -> None:
    if doc.get("unchanged"):
        return
    issues = []
    raw = evidence(state, sources)
    if any(line.startswith("推算时间 · ") for line in lines):
        verified = _times(raw + "\n" + "\n".join(lines))
        unverified = _times(doc["summary"] + "\n" + doc["headline"]) - verified
        if unverified:
            issues.append(
                "摘要出现未核实的钟点 "
                + "、".join(sorted(unverified))
                + "。摘要只用原文和本轮时间工具算出的钟点，核对每段的先后。"
            )
    statements = [doc["summary"], doc["headline"], doc["title"]]
    for s in doc["sections"]:
        if s["kind"] == "choice":
            scopes = [_amount_type(row) for row in s["rows"]]
            if {"总价"} in scopes and {"单价"} in scopes:
                issues.append(
                    "同一组选项混用了总价和单价。用相同人数和计价范围重算 amount，在组标题写明范围，不能确定就全部省去金额字段。"
                )
        statements.append(s["title"])
        for row in s["rows"]:
            statements.extend(
                (row["label"], row["tag"], row["text"], *row.get("when", {}).values())
            )
    if claim := unsupported("\n".join(statements), raw):
        issues.append(
            f"没有找到「{claim}」的原文证据。包括时间线和所有备选在内，一律写成待办或询问，不得假定主人或你做完了。"
        )
    if issues:
        raise InvalidPage(" ".join(issues))


def review_letters(state: Data, parts: list[Data]) -> None:
    """Even a correct static draft can be addressed to yesterday's choice."""
    groups = [s for s in parts if s["kind"] == "choice"]
    if not any(s["kind"] == "draft" for s in parts):
        return
    raw = evidence(state, state.get("sources", []))
    for letter in parts:
        if letter["kind"] != "draft":
            continue
        reasons = []
        message = letter["title"] + "\n" + "\n".join(r["text"] for r in letter["rows"])
        if claim := unsupported(message, raw):
            reasons.append(f"信里有「{claim}」，资料中没有这句话。请核实实际进度。")
        for group in groups:
            chosen = next((r for r in group["rows"] if r["selected"]), None)
            if not chosen:
                continue
            for other in group["rows"]:
                label = other["label"]
                if (
                    not other["selected"]
                    and len(label) >= 2
                    and label in message
                    and label not in chosen["label"]
                ):
                    reasons.append(
                        f"你选了「{chosen['label']}」，信里还提到「{label}」。请检查收件人和正文。"
                    )
                    break
            else:
                if chosen["id"] != group["pick"] and not any(
                    r.get("dependsOn") == group["id"] and not r.get("locked")
                    for r in letter["rows"]
                ):
                    reasons.append(
                        f"已改选「{chosen['label']}」，这封信没有跟着改。请检查收件人、日期和措辞。"
                    )
        if reasons:
            letter["attention"] = reasons
