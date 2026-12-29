"""Real mailbox for DQX's mail tools. Each call owns its TLS connection."""

import imaplib
import logging
import os
import re
import smtplib
import ssl
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email import policy
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage, MIMEPart
from email.parser import BytesHeaderParser, BytesParser
from email.utils import format_datetime
from html.parser import HTMLParser
from typing import Any
from uuid import uuid4

from mcp import MCPError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import INTERNAL_ERROR

from .store import Record


def _required(key: str) -> str:
    if not (value := os.getenv(key)):
        raise ToolError(f"Missing {key}")
    return value


def _clean(value: str) -> str:
    return value.replace(_required("DQX_MAIL_PASSWORD"), "[redacted]")


@contextmanager
def _protect(protocol: str) -> Iterator[None]:
    # The SDK logs unexpected exceptions with a traceback. Provider errors
    # may include the original authentication command or its arguments.
    try:
        yield
    except (ToolError, MCPError):
        raise
    except Exception as exc:  # noqa: BLE001 - sanitize every provider error at the boundary
        raise ToolError(f"{protocol} failed ({type(exc).__name__})") from None


def _ok(response: tuple[str, list[Any]]) -> list[Any]:
    status, data = response
    if status != "OK":
        raise ToolError("IMAP request rejected")
    return data


@contextmanager
def _disconnect(close: Callable[[], object]) -> Iterator[None]:
    try:
        yield
    finally:
        try:
            close()
        except (imaplib.IMAP4.error, OSError):
            # Cleanup cannot change a confirmed or uncertain write into a failure.
            logging.getLogger(__name__).warning(
                "Mail connection failed to close cleanly"
            )


@contextmanager
def _imap() -> Iterator[imaplib.IMAP4_SSL]:
    with _protect("IMAP"):
        client = imaplib.IMAP4_SSL(
            _required("DQX_IMAP_HOST"),
            int(os.getenv("DQX_IMAP_PORT", "993")),
            ssl_context=ssl.create_default_context(),
            timeout=10,
        )
        with _disconnect(client.logout):
            client.login(_required("DQX_MAIL_USER"), _required("DQX_MAIL_PASSWORD"))
            if "ID" in client.capabilities:
                _ok(client.xatom("ID", '("name" "dqx" "version" "0.1")'))
            yield client


def _inbox(client: imaplib.IMAP4) -> str:
    _ok(client.select("INBOX", readonly=True))
    validity = client.response("UIDVALIDITY")[1][0]
    if not validity or not re.fullmatch(rb"[1-9][0-9]*", validity):
        raise ToolError("Missing UIDVALIDITY")
    return validity.decode("ascii")


def _search(client: imaplib.IMAP4, query: str, since: datetime | None) -> list[int]:
    criteria = ["SINCE", imaplib.Time2Internaldate(since)[1:12]] if since else []
    if "\x00" in query or "\r" in query or "\n" in query:
        raise ToolError("Invalid search text")
    literals = []
    for term in query.split():
        if term.isascii():
            quoted = '"' + term.replace("\\", "\\\\").replace('"', '\\"') + '"'
            criteria.extend(
                ["OR", "SUBJECT", quoted, "OR", "FROM", quoted, "BODY", quoted]
            )
        else:
            literals.append(term.encode("utf-8"))

    def search(*args: str) -> set[int]:
        data = _ok(client.uid("SEARCH", *args))
        return {int(uid) for uid in data[0].split()}

    matches = None if literals else search(*(criteria or ["ALL"]))
    # IMAP4rev1 requires literals for non-ASCII. imaplib sends one literal
    # at the end of a command, so union fields and intersect search terms.
    for literal in literals:
        term_matches: set[int] = set()
        for field in ("SUBJECT", "FROM", "BODY"):
            client.literal = literal
            term_matches.update(search("CHARSET", "UTF-8", *criteria, field))
        matches = term_matches if matches is None else matches & term_matches
        if not matches:
            break
    return sorted(matches or (), reverse=True)[:20]


def _headers(key: str, message: EmailMessage) -> Record:
    result = {"id": key}
    for name in ("from", "to", "subject"):
        if header := message[name]:
            result[name] = _clean(str(header))[:512]
    if date := getattr(message["Date"], "datetime", None):
        result["date"] = date.isoformat()
    return result


def _fetch(
    client: imaplib.IMAP4, uids: list[int], attributes: str
) -> dict[int, tuple[bytes, bytes]]:
    if not uids:
        return {}
    rows = _ok(client.uid("FETCH", ",".join(map(str, uids)), f"(UID {attributes})"))
    messages = {}
    for i, row in enumerate(rows):
        if not isinstance(row, tuple):
            continue
        fields, raw = row
        # The UID may follow the header literal in the FETCH response.
        if i + 1 < len(rows) and isinstance(rows[i + 1], bytes):
            fields += rows[i + 1]
        match = re.search(rb"\bUID (\d+)\b", fields, re.IGNORECASE)
        if not match:
            raise ToolError("Missing FETCH UID")
        messages[int(match[1])] = fields, raw
    return messages


def _read(client: imaplib.IMAP4, uid: int) -> tuple[EmailMessage, bool]:
    limit = 1024 * 1024
    first = _fetch(client, [uid], f"RFC822.SIZE BODY.PEEK[]<0.{limit + 1}>").get(uid)
    if first is None:
        raise ToolError("Unknown id")
    fields, raw = first
    match = re.search(rb"\bRFC822\.SIZE (\d+)\b", fields, re.IGNORECASE)
    size = int(match[1]) if match else len(raw)
    # A mixed message can have another visible body after a large attachment.
    # Only join a bounded, verified continuation, overlapping the probe byte.
    if (
        len(raw) == limit + 1
        and match is not None
        and len(raw) <= size <= 4 * limit
        and BytesHeaderParser(policy=policy.default).parsebytes(raw).get_content_type()
        == "multipart/mixed"
    ):
        tail = _fetch(client, [uid], f"BODY.PEEK[]<{limit}.{size - limit + 1}>").get(
            uid
        )
        if (
            tail
            and f"BODY[]<{limit}>".encode() in tail[0].upper()
            and len(tail[1]) == size - limit
            and tail[1][:1] == raw[-1:]
        ):
            raw = raw[:limit] + tail[1]
            limit = size
    return BytesParser(policy=policy.default).parsebytes(raw[:limit]), (
        len(raw) > limit or len(raw) != size
    )


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("head", "script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("head", "script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _visible_parts(message: MIMEPart) -> Iterator[MIMEPart]:
    # A mixed message may continue below a PDF in the same format as its
    # introduction. Walk all inline segments, never descend into attachments
    # or an encapsulated message. Related resources belong to their root.
    if message.is_attachment() or message.get_filename():
        return
    kind = message.get_content_type()
    if kind in {"text/plain", "text/html"}:
        yield message
    elif kind == "multipart/related":
        parts = list(message.iter_parts())
        if parts:
            start = message.get_param("start")
            root = next(
                (p for p in parts if start and p.get("Content-ID") == start),
                parts[0],
            )
            yield from _visible_parts(root)
    elif message.get_content_maintype() == "multipart":
        for part in message.iter_parts():
            yield from _visible_parts(part)


def _body(message: EmailMessage) -> str:
    # Plain alternatives can be placeholders. Keep distinct visible text.
    versions: dict[str, str] = {}
    for part in _visible_parts(message):
        text = part.get_content()
        if part.get_content_subtype() == "html":
            parser = _Text()
            parser.feed(text)
            parser.close()
            text = " ".join(" ".join(parser.parts).split())
        cleaned = _clean(text.strip())
        if cleaned:
            versions.setdefault(" ".join(cleaned.split()), cleaned)
    return "\n\n".join(versions.values())


def _drafts(client: imaplib.IMAP4) -> str:
    def locate(*args: str) -> str | None:
        for line in _ok(client.list(*args)):
            if not isinstance(line, bytes):
                continue
            flags, _, rest = line.partition(b") ")
            if b"\\drafts" in flags[1:].lower().split():
                # Retain the server's quoting and modified UTF-7 mailbox name.
                return rest.split(b" ", 1)[1].decode("ascii")
        return None

    # imaplib caches the greeting's capabilities. SPECIAL-USE may appear
    # only after authentication and only on a request with RETURN.
    if "SPECIAL-USE" not in client.capabilities:
        if folder := locate():
            return folder
        if b"SPECIAL-USE" not in b" ".join(_ok(client.capability())).upper().split():
            raise ToolError("No IMAP Drafts folder advertised")
    if folder := locate('""', '"*" RETURN (SPECIAL-USE)'):
        return folder
    raise ToolError("No IMAP Drafts folder advertised")


def _changes(client: imaplib.IMAP4, after: str | None, through: str | None) -> Record:
    epoch = _inbox(client)
    uid_next = client.response("UIDNEXT")[1][0]
    if not uid_next or not uid_next.isdigit() or int(uid_next) < 1:
        raise ToolError("Missing UIDNEXT")
    tip = int(uid_next) - 1

    def number(key: str | None) -> int:
        if key is None:
            return tip
        match = re.fullmatch(r"([1-9][0-9]*):([0-9]+)", key)
        if not match or match[1] != epoch or int(match[2]) > tip:
            raise ToolError("Mailbox changed or invalid checkpoint")
        return int(match[2])

    start, end = number(after), number(through)
    if start > end:
        raise ToolError("Invalid range")
    # UIDs can have holes. Use closed intervals, never N:* which can
    # include the last old message even when N is beyond the largest UID.
    stop = min(end, start + 512)
    uids = []
    if stop > start:
        found = _ok(client.uid("SEARCH", "UID", f"{start + 1}:{stop}"))
        if not found or not isinstance(found[0], bytes):
            raise ToolError("Incomplete search")
        uids = sorted({int(uid) for uid in found[0].split()})
        if any(not start < uid <= stop for uid in uids):
            raise ToolError("Out-of-range UID")
        if len(uids) > 8:
            uids = uids[:8]
            stop = uids[-1]
    return {
        "ids": [f"{epoch}:{uid}" for uid in uids],
        "next": f"{epoch}:{stop}",
        "upper": f"{epoch}:{end}",
    }


def _send(message: EmailMessage, recipient: Address) -> None:
    sender = _required("DQX_MAIL_USER")
    password = _required("DQX_MAIL_PASSWORD")
    with _protect("SMTP"):
        smtp = smtplib.SMTP_SSL(
            _required("DQX_SMTP_HOST"),
            int(os.getenv("DQX_SMTP_PORT", "465")),
            local_hostname="dqx.invalid",
            context=ssl.create_default_context(),
            timeout=10,
        )
        with _disconnect(smtp.close):
            smtp.login(sender, password)
            try:
                smtp.send_message(
                    message, from_addr=sender, to_addrs=[recipient.addr_spec]
                )
            except (
                smtplib.SMTPResponseException,
                smtplib.SMTPRecipientsRefused,
                smtplib.SMTPNotSupportedError,
            ):
                raise ToolError("SMTP rejected the email") from None
            except OSError:
                # A protocol error leaves no tool result. Replay.NEVER then
                # goes to reconciliation even if DATA reached the server.
                raise MCPError(INTERNAL_ERROR, "SMTP delivery unconfirmed") from None


def server(now: Callable[[], datetime]) -> MCPServer:
    """Expose the local mailbox interface over IMAP and SMTP."""
    app = MCPServer("mail", log_level="WARNING")

    @app.tool()
    def mail_search(query: str = "", days: int | None = None) -> Record:
        """Search inbox sender, subject and body. Optional days limits dated messages."""
        if days is not None and days <= 0:
            raise ToolError("days must be positive")
        with _imap() as client:
            validity = _inbox(client)
            since = now() - timedelta(days=days) if days else None
            uids = _search(client, query, since)
            rows = _fetch(
                client, uids, "BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)]<0.8192>"
            )
            headers = {
                uid: BytesHeaderParser(policy=policy.default).parsebytes(raw[:8192])
                for uid, (_, raw) in rows.items()
            }
            # Messages can be expunged between SEARCH and FETCH.
            return {
                "messages": [
                    _headers(f"{validity}:{uid}", headers[uid])
                    for uid in uids
                    if uid in headers
                ]
            }

    @app.tool()
    def mail_changes(after: str | None = None, through: str | None = None) -> Record:
        """Start at the inbox tip, or page through new ids in arrival order."""
        with _imap() as client:
            return _changes(client, after, through)

    @app.tool()
    def mail_read(id: str, max_chars: int = 16000) -> Record:
        """Read one inbox message by its search result id, without marking it seen."""
        match = re.fullmatch(r"([1-9][0-9]*):([1-9][0-9]*)", id)
        if not match or not 1 <= max_chars <= 64000:
            raise ToolError("Unknown id or invalid length")
        with _imap() as client:
            if _inbox(client) != match[1]:
                raise ToolError("Unknown id")
            message, clipped = _read(client, int(match[2]))
            names = [
                _clean(name)[:255]
                for part in message.walk()
                if (name := part.get_filename())
            ]
            body = _body(message)
            result: Record = _headers(id, message) | {
                "body": body[:max_chars],
                "attachments": names[:50],
            }
            if (
                clipped
                or len(body) > max_chars
                or any(part.defects for part in message.walk())
                or any(
                    len(str(message.get(field, ""))) > 512
                    for field in ("from", "subject")
                )
            ):
                result["truncated"] = True
            return result

    def save(ctx: Context, to: str, subject: str, body: str, *, draft: bool) -> Record:
        if not to.strip():
            raise ToolError("Missing recipient")
        key = (ctx.request_context.meta or {}).get("execution_id") or uuid4().hex
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ToolError("Invalid execution id")
        password = _required("DQX_MAIL_PASSWORD")
        if any(password in field for field in (key, to, subject, body)):
            raise ToolError("Cannot include mailbox credentials")
        try:
            recipient = Address(addr_spec=to)
            if not recipient.domain:
                raise ValueError("Missing recipient domain")
            message = EmailMessage(policy=policy.SMTP)
            message["From"] = _required("DQX_MAIL_USER")
            message["To"] = recipient
            message["Subject"] = subject
            message["Date"] = format_datetime(now())
            message["Message-ID"] = f"<{key}@dqx.invalid>"
            message.set_content(body, cte="base64")
        except (ValueError, MessageError):
            raise ToolError("Cannot prepare email") from None
        if draft:
            with _imap() as client:
                folder = _drafts(client)
                try:
                    _ok(client.append(folder, r"(\Draft)", None, message.as_bytes()))
                except (imaplib.IMAP4.abort, OSError):
                    raise MCPError(INTERNAL_ERROR, "Draft save unconfirmed") from None
        else:
            _send(message, recipient)
        return {"id": key, "to": to, "subject": subject, "body": body}

    @app.tool()
    def mail_send(to: str, subject: str, body: str, ctx: Context) -> Record:
        """Send one email to a single recipient after owner approval."""
        return save(ctx, to, subject, body, draft=False)

    @app.tool()
    def mail_save_draft(to: str, subject: str, body: str, ctx: Context) -> Record:
        """Save a draft without delivering it."""
        return save(ctx, to, subject, body, draft=True)

    return app


if __name__ == "__main__":
    server(lambda: datetime.now(UTC)).run()
