"""Render the owner's final selection once. A file is neither a send nor an import."""

import base64
import hashlib
import re
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from io import BytesIO
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from dqx.app import items

from . import page
from .compose import Data, InvalidPage, string

_MIME = {
    "ics": "text/calendar",
    "eml": "message/rfc822",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
_NOTICE = {
    "ics": "只保存一个日历文件。尚未导入，不含邀请或提醒。请在日历里核对后添加。",
    "eml": "只保存一封未发送的纯文字邮件。邮箱可能以预览方式打开，请核对后自行编辑或发送。",
    "xlsx": "只保存一份新表格。所有单元格均为文本，不会更新原工作簿。",
}
_CONTROL = re.compile(
    r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ufffe\uffff]"
)


def _text(
    value: object, limit: int, *, blank: bool = False, multiline: bool = False
) -> str:
    if not isinstance(value, str) or _CONTROL.search(value):
        raise InvalidPage("请使用普通文字，移除隐藏控制字符。")
    if not multiline and ("\r" in value or "\n" in value):
        raise InvalidPage("标题和收件人请各用一行。")
    return string(value.replace("\r\n", "\n").replace("\r", "\n"), limit, blank=blank)


def _selection(item: Data, body: Data) -> list[dict[str, str]]:
    if type(body.get("revision")) is not int or item["revision"] != body["revision"]:
        raise items.Conflict
    state = item["state"]
    if state.get("archived") or not state.get("page"):
        raise InvalidPage("请在当前可编辑的成果页选择内容。")
    selected = body.get("rows")
    if not isinstance(selected, list) or not 1 <= len(selected) <= 36:
        raise InvalidPage("请选择 1 至 36 行。")
    visible = page.index(page.view(state))
    result = []
    for row in selected:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or visible.pop(key, None) is None:
            raise InvalidPage("部分条目重复或已移除，请在当前版本重新选择。")
        # These two fields are the final wording. An intentional blank must not
        # fall back to the source label, note, suggestion, reference or price.
        label = _text(row.get("label", ""), 120, blank=True)
        text = _text(row.get("text", ""), 4000, blank=True, multiline=True)
        if not (label or text):
            raise InvalidPage("每行至少保留标题或正文中的一项。")
        result.append({"label": label, "text": text})
    return result


def _instant(raw: object, zone: ZoneInfo) -> datetime:
    if not isinstance(raw, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", raw
    ):
        raise InvalidPage("请填写日期和时间，精确到分钟。")
    try:
        wall = datetime.fromisoformat(raw)
        instants = set()
        for fold in (0, 1):
            utc = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if utc.astimezone(zone).replace(tzinfo=None) == wall:
                instants.add(utc)
    except (ValueError, OverflowError):
        raise InvalidPage("请检查日期和时间。") from None
    if not instants:
        raise InvalidPage("时钟切换跳过了这个时间，请换一个时间。")
    if len(instants) != 1:
        raise InvalidPage("时钟切换时这个时间出现两次，请换一个时间，或改用 UTC 填写。")
    return instants.pop()


def _escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("\n", r"\n")
        .replace(",", r"\,")
        .replace(";", r"\;")
    )


def _fold(line: str) -> bytes:
    # RFC 5545 counts UTF-8 octets, including the continuation space.
    out = bytearray()
    width = 0
    for character in line:
        data = character.encode()
        if width + len(data) > 75:
            out.extend(b"\r\n ")
            width = 1
        out.extend(data)
        width += len(data)
    return bytes(out) + b"\r\n"


def _calendar(preview: Data, body: Data) -> bytes:
    name = _text(body.get("timezone", ""), 100)
    if not re.fullmatch(r"(?:UTC|GMT|[A-Za-z]+(?:/[A-Za-z0-9_+-]+){1,3})", name):
        raise InvalidPage("请选择时区，例如 Asia/Shanghai 或 UTC。")
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise InvalidPage("找不到这个时区，请选择有效的城市时区或 UTC。") from None
    start, end = _instant(body.get("start"), zone), _instant(body.get("end"), zone)
    if start >= end:
        raise InvalidPage("结束时间需要晚于开始时间。")
    preview.update(
        start=body["start"],
        end=body["end"],
        timezone=name,
        start_utc=start.isoformat().replace("+00:00", "Z"),
        end_utc=end.isoformat().replace("+00:00", "Z"),
    )
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//DQX//Local Calendar//ZH",
        "BEGIN:VEVENT",
        f"UID:{uuid4().urn}",
        f"DTSTAMP:{datetime.now(UTC):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{start.year:04d}{start:%m%dT%H%M%SZ}",
        f"DTEND:{end.year:04d}{end:%m%dT%H%M%SZ}",
        "SUMMARY:" + _escape(preview["title"]),
        "DESCRIPTION:" + _escape(preview["body"]),
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return b"".join(_fold(line) for line in lines)


def _email(preview: Data, body: Data) -> bytes:
    to = _text(body.get("to", ""), 254, blank=True)
    msg = EmailMessage(policy=policy.SMTP)
    msg["X-Unsent"] = "1"
    msg["Subject"] = preview["title"]
    if to:
        local, _, domain = to.partition("@")
        if (
            len(local) > 64
            or not re.fullmatch(r"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*", local)
            or "." not in domain
            or any(
                not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                for part in domain.split(".")
            )
        ):
            raise InvalidPage("收件人可留空，或填写一个普通邮箱地址。")
        msg["To"] = to
    preview["to"] = to
    msg.set_content(
        preview["body"].replace("\n", "\r\n").encode(),
        maintype="text",
        subtype="plain",
        cte="base64",
        params={"charset": "utf-8"},
    )
    content = msg.as_bytes()
    # A literal encoded-word in the subject can otherwise change on opening.
    parsed = BytesParser(policy=policy.default).parsebytes(content)
    if str(parsed["Subject"]) != preview["title"] or str(parsed.get("To", "")) != to:
        raise InvalidPage("邮件标题或收件人有特殊编码，请改用普通文字。")
    return content


def _workbook(preview: Data) -> bytes:
    book = Workbook()
    book.properties.creator = None
    sheet = book.active
    assert sheet is not None
    sheet.title = "DQX"
    sheet.column_dimensions["A"].width = 32
    sheet.column_dimensions["B"].width = 84
    sheet.freeze_panes = "A3"
    sheet.sheet_view.showGridLines = False
    sheet.merge_cells("A1:B1")
    rows = [(preview["title"],), ("标题", "正文")]
    rows.extend((r["label"], r["text"]) for r in preview["rows"])
    for i, row in enumerate(rows, 1):
        if i <= 2:
            sheet.row_dimensions[i].height = 54 if i == 1 else 26
        for j, text in enumerate(row, 1):
            cell = sheet.cell(i, j, value=text)
            # openpyxl infers a formula for '=…'. Force an inline string even
            # for formula-like text, error literals, leading zeros and URLs.
            cell.data_type = "s"
            cell.number_format = "@"
            cell.font = Font(
                name="Calibri",
                size=15 if i == 1 else 11,
                bold=i <= 2,
                color="FFFFFF" if i == 1 else "183C34",
            )
            colors = {1: "265A4B", 2: "DEEFE7"}
            background = colors.get(i, "F3F8F6" if i % 2 else "FFFFFF")
            cell.fill = PatternFill("solid", fgColor=background)
            cell.alignment = Alignment(
                wrap_text=True, vertical="center", horizontal="left"
            )
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def build(item: Data, body: Data) -> Data:
    """Return an edit-safe preview and the exact download bytes from this revision."""
    kind = body.get("format")
    if not isinstance(kind, str) or kind not in _MIME:
        raise InvalidPage("请选择日历、邮件草稿或 Excel 表格。")
    rows = _selection(item, body)
    preview: Data = {"title": _text(body.get("title", ""), 120), "rows": rows}
    if kind == "xlsx":
        content = _workbook(preview)
    else:
        separator = "\n" if kind == "eml" else " · "
        preview["body"] = "\n\n".join(
            separator.join(filter(None, (r["label"], r["text"]))) for r in rows
        )
        content = _email(preview, body) if kind == "eml" else _calendar(preview, body)
    return {
        "format": kind,
        "filename": f"DQX.{kind}",
        "mime": _MIME[kind],
        "notice": _NOTICE[kind],
        "sha256": hashlib.sha256(content).hexdigest(),
        "base64": base64.b64encode(content).decode("ascii"),
        "preview": preview,
    }
