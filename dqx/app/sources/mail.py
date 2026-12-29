"""Extract one exported message without opening an inbox or decoding attachments."""

from collections.abc import Iterator
from email import message_from_bytes, policy
from email.errors import MessageError
from email.message import MIMEPart
from email.utils import parsedate_to_datetime

from .common import Snapshot, SourceError, decode, excerpt
from .formats import PageText


def _body_parts(part: MIMEPart) -> Iterator[MIMEPart]:
    if part.get_content_disposition() == "attachment" or part.get_filename():
        return
    if part.get_content_maintype() == "multipart":
        for child in part.iter_parts():
            yield from _body_parts(child)
    elif part.get_content_type() in {"text/plain", "text/html"}:
        yield part


def _stamp(value: str) -> str:
    try:
        stamp = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return "未知"
    return stamp.isoformat(sep=" ") + ("（时区未知）" if stamp.tzinfo is None else "")


def mail(name: str, raw: bytes) -> Snapshot:
    try:
        message = message_from_bytes(raw, policy=policy.default)
        if not message.keys() or message.defects:
            raise SourceError("邮件格式不完整，请重新导出 .eml 文件。")
        title = str(message.get("Subject") or name)
        lines = [f"主题 {title}", "发件时间 " + _stamp(str(message.get("Date") or ""))]
        received = str(message.get("Received") or "")
        if ";" in received:
            lines.append("接收记录时间 " + _stamp(received.rsplit(";", 1)[1].strip()))
        parts = sorted(
            _body_parts(message), key=lambda p: p.get_content_type() != "text/plain"
        )
        for part in parts:
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                continue
            body = decode(payload, part.get_content_charset())
            if part.defects:
                raise SourceError("邮件正文编码不完整，请重新导出或粘贴正文。")
            if part.get_content_type() == "text/html":
                body = PageText().parse(body)
            if body.strip():
                return excerpt("mail", title, "\n".join([*lines, "", body]))
    except SourceError:
        raise
    except (LookupError, ValueError, TypeError, MessageError, RecursionError):
        raise SourceError("无法解析邮件，请重新导出 .eml 或粘贴正文。") from None
    raise SourceError("没有读到邮件正文。DQX 不读取附件，请直接导入需要的文字。")
