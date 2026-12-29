import asyncio
import imaplib
import re
import smtplib
from contextlib import aclosing
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from mcp import Client, MCPError

from dqx.hands.mcp import MCP
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event
from mcp_servers import imap, mail
from tests.fake import FakeModel
from tests.test_interactions import wait_for_approval
from tests.test_mcp_servers import call
from tests.test_runtime import Clock, until_done
from tests.test_taint import use

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
SECRET = "fake-app-code"
LETTER = {"to": "mentor@localhost", "subject": "面试", "body": "明天可以"}


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, Mock]:
    for key, value in {
        "DQX_IMAP_HOST": "inbox.test",
        "DQX_SMTP_HOST": "outbox.test",
        "DQX_MAIL_USER": "owner@localhost",
        "DQX_MAIL_PASSWORD": SECRET,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("DQX_IMAP_PORT", raising=False)
    monkeypatch.delenv("DQX_SMTP_PORT", raising=False)
    inbox = MagicMock()
    inbox.return_value.capabilities = ("ID",)
    inbox.return_value.xatom.return_value = ("OK", [])
    inbox.return_value.select.return_value = ("OK", [b"1"])
    inbox.return_value.response.return_value = ("UIDVALIDITY", [b"123"])
    smtp = Mock()
    monkeypatch.setattr(imaplib, "IMAP4_SSL", inbox)
    monkeypatch.setattr(smtplib, "SMTP_SSL", smtp)
    return inbox, smtp


async def test_tool_schemas_match_local_mailbox(tmp_path: Path) -> None:
    async with (
        Client(mail.server(tmp_path, lambda: NOW)) as local,
        Client(imap.server(lambda: NOW)) as real,
    ):

        async def schemas(client: Client) -> dict[str, object]:
            return {
                t.name: (t.input_schema, t.output_schema)
                for t in (await client.list_tools()).tools
            }

        assert await schemas(real) == await schemas(local)


async def test_search_then_read_html_after_reconnect(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, _ = clients
    inbox = factory.return_value
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "招聘 <jobs@localhost>"
    message["To"] = "owner@localhost"
    message["Subject"] = "实习面试邀请"
    message["Date"] = NOW
    message.set_content(
        "<head><style>hidden</style></head><p>周五 &amp; 周六</p><script>hidden</script>",
        subtype="html",
    )
    message.add_attachment("private attachment text", filename="邀请.txt")
    raw = message.as_bytes()
    assert b"=?utf-8?" in raw
    headers = raw.split(b"\r\n\r\n")[0]
    inbox.uid.side_effect = [
        ("OK", [b"9"]),
        ("OK", [b""]),
        ("OK", [b"9 25"]),
        (
            "OK",
            [
                (b"1 (UID 9 BODY[HEADER] {100}", headers),
                b")",
                (b"2 (BODY[HEADER] {100}", headers),
                b" UID 25)",
            ],
        ),
        ("OK", [(b"2 (UID 25 BODY[]<0> {500}", raw), b")"]),
    ]
    async with Client(imap.server(lambda: NOW)) as server:
        found = await call(server, "mail_search", query='jo"bs 面试', days=2)
        first, second = found["messages"]
        assert [first["id"], second["id"]] == ["123:25", "123:9"]
        assert first["subject"] == "实习面试邀请" and "body" not in first
        assert first["date"] == NOW.isoformat()
        assert first["from"] == "招聘 <jobs@localhost>"
        assert inbox.literal == "面试".encode()
        for request, field in zip(
            inbox.uid.call_args_list, ("SUBJECT", "FROM", "BODY"), strict=False
        ):
            assert request.args[:5] == (
                "SEARCH",
                "CHARSET",
                "UTF-8",
                "SINCE",
                "10-Dec-2026",
            )
            assert request.args[-1] == field
            assert request.args.count(r'"jo\"bs"') == 3
        result = await call(server, "mail_read", id=first["id"])
        assert result == {**first, "body": "周五 & 周六", "attachments": ["邀请.txt"]}
        assert factory.call_count == 2
        assert factory.call_args.args == ("inbox.test", 993)
        assert factory.call_args.kwargs["ssl_context"].check_hostname
        inbox.select.assert_called_with("INBOX", readonly=True)
        assert inbox.xatom.call_args.args[0] == "ID"
        assert inbox.uid.call_args.args[:2] == ("FETCH", "25")
        assert "BODY.PEEK[]" in inbox.uid.call_args.args[2]
        inbox.response.return_value = ("UIDVALIDITY", [b"124"])
        for key in (first["id"], "124:1,*"):
            assert (await server.call_tool("mail_read", {"id": key})).is_error
        assert inbox.uid.call_count == 5


@pytest.mark.parametrize("plain", ["", "View in HTML", "周五面试，请确认时间"])
async def test_alternative_body_preserves_the_invitation_once(
    clients: tuple[MagicMock, Mock], plain: str
) -> None:
    factory, _ = clients
    message = EmailMessage()
    message["From"] = "mentor@localhost"
    message.set_content(plain)
    message.add_alternative("<p>周五面试，请确认时间</p>", subtype="html")
    factory.return_value.uid.return_value = (
        "OK",
        [(b"1 (UID 9 BODY[]", message.as_bytes())],
    )
    async with Client(imap.server(lambda: NOW)) as server:
        result = await call(server, "mail_read", id="123:9")
        assert result["body"].count("周五面试，请确认时间") == 1


async def test_bounded_inbox_and_plain_text(clients: tuple[MagicMock, Mock]) -> None:
    factory, _ = clients
    inbox = factory.return_value
    message = EmailMessage()
    message.set_content("A" * 30000)
    inbox.uid.side_effect = [
        ("OK", [b" ".join(str(i).encode() for i in range(1, 30))]),
        (
            "OK",
            [
                (f"1 (UID {i} BODY[HEADER]".encode(), b"Subject: reply")
                for i in range(10, 30)
            ],
        ),
        ("OK", [(b"1 (UID 29 BODY[]", message.as_bytes())]),
        ("OK", [(b"1 (UID 29 BODY[]", message.as_bytes())]),
        ("OK", [None]),
    ]
    async with Client(imap.server(lambda: NOW)) as server:
        assert (await server.call_tool("mail_search", {"days": 0})).is_error
        found = await call(server, "mail_search")
        assert [m["id"] for m in found["messages"]] == [
            f"123:{i}" for i in range(29, 9, -1)
        ]
        assert inbox.uid.call_args_list[0].args == ("SEARCH", "ALL")
        assert len(inbox.uid.call_args.args[1].split(",")) == 20
        result = await call(server, "mail_read", id="123:29")
        assert result["body"] == "A" * 16000 and result["attachments"] == []
        assert result["truncated"] is True
        full = await call(server, "mail_read", id="123:29", max_chars=30000)
        assert full["body"] == "A" * 30000 and not full.get("truncated")
        assert (await server.call_tool("mail_read", {"id": "123:29"})).is_error


async def test_partial_fetch_marks_even_a_short_visible_body(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, _ = clients
    raw = b"From: mentor@localhost\r\n\r\nok".ljust(1024 * 1024)

    def fetch(
        command: str, uid: str, query: str
    ) -> tuple[str, list[tuple[bytes, bytes]]]:
        limit = int(query.split("<0.")[1].split(">")[0])
        return "OK", [(f"1 (UID {uid} BODY[]<0>".encode(), raw[:limit])]

    factory.return_value.uid.side_effect = fetch
    async with Client(imap.server(lambda: NOW)) as server:
        whole = await call(server, "mail_read", id="123:1")
        assert whole["body"] == "ok" and not whole.get("truncated")
        raw += b"Friday"
        partial = await call(server, "mail_read", id="123:2")
        assert partial["body"] == "ok" and partial["truncated"] is True


@pytest.mark.parametrize(
    ("pdf_mib", "fault"),
    [
        (2, ""),
        (2, "missing-size"),
        (2, "wrong-offset"),
        (2, "short-read"),
        (2, "missing-boundary"),
        (4, ""),
    ],
)
async def test_mixed_read_follows_the_body_past_an_attachment_only_when_complete(
    clients: tuple[MagicMock, Mock], pdf_mib: int, fault: str
) -> None:
    factory, _ = clients
    message = EmailMessage(policy=policy.SMTP)
    message.set_content("请查看附件")
    message.add_attachment(
        b"%PDF-1.4\n" + b" " * (pdf_mib * 1024 * 1024) + b"\n%%EOF",
        maintype="application",
        subtype="pdf",
        filename="notice.pdf",
    )
    later = EmailMessage()
    later.set_content("<p>面试邀请</p>", subtype="html")
    message.attach(later)
    raw = message.as_bytes()
    if fault == "missing-boundary":
        raw = raw.rsplit(b"\r\n--", 1)[0]
    requested = []

    def fetch(command: str, uid: str, query: str) -> tuple[str, list[object]]:
        match = re.search(r"BODY\.PEEK\[\]<(\d+)\.(\d+)>", query)
        assert command == "FETCH" and match
        start, count = map(int, match.groups())
        requested.append(count)
        data = raw[start : start + count]
        if start and fault == "short-read":
            data = data[:-10]
        offset = 0 if fault == "wrong-offset" else start
        size = (
            f" RFC822.SIZE {len(raw)}"
            if "RFC822.SIZE" in query and fault != "missing-size"
            else ""
        )
        return "OK", [
            (f"1 (BODY[]<{offset}>".encode(), data),
            f"{size} UID {uid})".encode(),
        ]

    factory.return_value.uid.side_effect = fetch
    async with Client(imap.server(lambda: NOW)) as server:
        result = await call(server, "mail_read", id="123:7")
    assert result["attachments"] == ["notice.pdf"]
    assert result["body"].startswith("请查看附件")
    assert sum(requested) <= 4 * 1024 * 1024 + 2
    if fault or pdf_mib == 4:
        assert result["truncated"] is True
        if pdf_mib == 4 or fault == "missing-size":
            assert len(requested) == 1
    else:
        assert not result.get("truncated")
        assert "面试邀请" in result["body"]


async def test_read_marks_a_clipped_subject_even_with_a_complete_body(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, _ = clients
    message = EmailMessage()
    message["Subject"] = "Re: " * 128 + "面试邀请"
    message.set_content("请确认时间")
    factory.return_value.uid.return_value = (
        "OK",
        [(b"1 (UID 3 BODY[]", message.as_bytes())],
    )
    async with Client(imap.server(lambda: NOW)) as server:
        result = await call(server, "mail_read", id="123:3")
        assert result["body"] == "请确认时间" and "面试邀请" not in result["subject"]
        assert result["truncated"] is True


def mailbox_status(
    inbox: MagicMock, uid_next: bytes | None, validity: bytes = b"123"
) -> None:
    values = {"UIDVALIDITY": validity, "UIDNEXT": uid_next}
    inbox.response.side_effect = lambda name: (name, [values[name]])


async def test_changes_freeze_the_upper_bound_across_a_burst(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, _ = clients
    inbox = factory.return_value
    uids = [5]

    def search(command: str, field: str, interval: str) -> tuple[str, list[bytes]]:
        assert (command, field) == ("SEARCH", "UID")
        low, high = map(int, interval.split(":"))
        found = [str(uid) for uid in reversed(uids) if low <= uid <= high]
        return "OK", [" ".join(found).encode()]

    inbox.uid.side_effect = search
    async with Client(imap.server(lambda: NOW)) as server:
        mailbox_status(inbox, b"6")
        baseline = await call(server, "mail_changes")
        assert baseline["ids"] == [] and baseline["next"] == baseline["upper"]
        burst = list(range(6, 48, 2))
        uids.extend(burst)
        mailbox_status(inbox, b"47")
        page = await call(server, "mail_changes", after=baseline["next"])
        upper = page["upper"]
        seen = page["ids"]
        assert 0 < len(seen) <= 8
        uids.append(47)
        mailbox_status(inbox, b"48")
        while page["next"] != upper:
            page = await call(server, "mail_changes", after=page["next"], through=upper)
            assert page["upper"] == upper and 0 < len(page["ids"]) <= 8
            seen.extend(page["ids"])
            assert len(seen) <= len(burst)
        assert seen == [f"123:{uid}" for uid in burst]
        later = await call(server, "mail_changes", after=upper)
        assert later["ids"] == ["123:47"]


async def test_changes_cross_an_empty_interval_and_detect_a_lost_message(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, _ = clients
    inbox = factory.return_value
    mailbox_status(inbox, b"601")
    inbox.uid.side_effect = [("OK", [b""]), ("OK", [b"600"]), ("OK", [None])]
    async with Client(imap.server(lambda: NOW)) as server:
        empty = await call(server, "mail_changes", after="123:0")
        assert empty["ids"] == [] and empty["next"] not in ("123:0", empty["upper"])
        page = await call(
            server, "mail_changes", after=empty["next"], through=empty["upper"]
        )
        assert page["ids"] == ["123:600"] and page["next"] == empty["upper"]
        # Expunged after SEARCH. A failed FETCH must leave a gap for the watcher.
        assert (await server.call_tool("mail_read", {"id": page["ids"][0]})).is_error


async def test_changes_reject_an_unusable_baseline(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, _ = clients
    async with Client(imap.server(lambda: NOW)) as server:
        for uid_next, validity in (
            (None, b"123"),
            (b"0", b"123"),
            (b"1", b"0"),
            (b"1", b"0123"),
        ):
            mailbox_status(factory.return_value, uid_next, validity)
            assert (await server.call_tool("mail_changes", {})).is_error


async def test_changes_reject_stale_checkpoints_and_incomplete_search(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, _ = clients
    inbox = factory.return_value
    mailbox_status(inbox, b"10", b"124")
    async with Client(imap.server(lambda: NOW)) as server:
        for args in (
            {"after": "123:1"},
            {"after": "124:1", "through": "123:9"},
            {"after": "124:10"},
            {"after": "124:6", "through": "124:5"},
        ):
            assert (await server.call_tool("mail_changes", args)).is_error
        inbox.uid.assert_not_called()
        for data in ([None], [b"5 6"], [b"6 10"]):
            inbox.uid.return_value = ("OK", data)
            assert (await server.call_tool("mail_changes", {"after": "124:5"})).is_error


async def test_draft_only_uses_flagged_folder(clients: tuple[MagicMock, Mock]) -> None:
    factory, smtp = clients
    inbox = factory.return_value
    inbox.list.return_value = (
        "OK",
        [b'() "/" Drafts', rb'(\HasNoChildren \Drafts) "/" "My &g0l6P3ux-"'],
    )
    inbox.append.return_value = ("OK", [b"saved"])
    async with Client(imap.server(lambda: NOW)) as server:
        draft = await call(server, "mail_save_draft", **LETTER)
        assert draft == {"id": draft["id"], **LETTER}
        folder, flags, _, raw = inbox.append.call_args.args
        assert folder == '"My &g0l6P3ux-"' and flags == r"(\Draft)"
        message = BytesParser(policy=policy.default).parsebytes(raw)
        assert message["Message-ID"] == f"<{draft['id']}@dqx.invalid>"
        assert message["Subject"] == LETTER["subject"]
        assert message.get_content().strip() == LETTER["body"]
        inbox.list.return_value = ("OK", [b'() "/" INBOX'])
        inbox.capability.return_value = ("OK", [b"IMAP4rev1 ID"])
        assert (await server.call_tool("mail_save_draft", LETTER)).is_error
    inbox.append.assert_called_once()
    smtp.assert_not_called()


async def test_draft_special_use_only_advertised_after_login(
    clients: tuple[MagicMock, Mock],
) -> None:
    factory, smtp = clients
    inbox = factory.return_value

    def capability() -> tuple[str, list[bytes]]:
        return "OK", [b"IMAP4rev1 SPECIAL-USE" if inbox.login.called else b"IMAP4rev1"]

    def folders(*args: str) -> tuple[str, list[bytes]]:
        if args == ('""', '"*" RETURN (SPECIAL-USE)'):
            return "OK", [rb'(\HasNoChildren \Drafts) "/" "My &g0l6P3ux-"']
        return "OK", [b'() "/" Drafts']

    inbox.capability.side_effect = capability
    inbox.list.side_effect = folders
    inbox.append.return_value = ("OK", [b"saved"])
    async with Client(imap.server(lambda: NOW)) as server:
        await call(server, "mail_save_draft", **LETTER)
    inbox.append.assert_called_once()
    assert inbox.append.call_args.args[0] == '"My &g0l6P3ux-"'
    smtp.assert_not_called()


async def test_send_uses_execution_id_and_one_recipient(
    clients: tuple[MagicMock, Mock],
) -> None:
    inbox, smtp = clients
    async with Client(imap.server(lambda: NOW)) as server:
        for bad in (
            {"body": SECRET},
            {"to": ""},
            {"to": "a@localhost,b@localhost"},
            {"subject": "hi\nBcc: b@localhost"},
        ):
            assert (await server.call_tool("mail_send", LETTER | bad)).is_error
        smtp.assert_not_called()
        result = await server.call_tool(
            "mail_send", LETTER, meta={"execution_id": "job-1"}
        )
        assert result.structured_content == {"id": "job-1", **LETTER}
    assert smtp.call_args.args == ("outbox.test", 465)
    assert smtp.call_args.kwargs["context"].check_hostname
    smtp.return_value.login.assert_called_once_with("owner@localhost", SECRET)
    sent = smtp.return_value.send_message.call_args
    assert sent.kwargs == {"from_addr": "owner@localhost", "to_addrs": [LETTER["to"]]}
    assert (
        sent.args[0]["Message-ID"] == f"<{result.structured_content['id']}@dqx.invalid>"
    )
    assert sent.args[0].get_content().strip() == LETTER["body"]
    inbox.assert_not_called()


async def test_lost_append_ack_and_explicit_smtp_rejection(
    clients: tuple[MagicMock, Mock], caplog: pytest.LogCaptureFixture
) -> None:
    factory, smtp = clients
    inbox = factory.return_value
    inbox.capabilities = ("SPECIAL-USE",)
    inbox.list.return_value = ("OK", [rb'(\Drafts) "." Drafts'])
    inbox.append.side_effect = imaplib.IMAP4.abort(SECRET)
    inbox.logout.side_effect = imaplib.IMAP4.abort(SECRET)
    smtp.return_value.send_message.side_effect = smtplib.SMTPDataError(
        554, SECRET.encode()
    )
    async with Client(imap.server(lambda: NOW)) as server:
        with pytest.raises(MCPError, match="Draft save unconfirmed"):
            await server.call_tool("mail_save_draft", LETTER)
        rejected = await server.call_tool("mail_send", LETTER)
        assert rejected.is_error and "SMTP rejected" in str(rejected.content)
    inbox.append.assert_called_once()
    smtp.return_value.send_message.assert_called_once()
    assert SECRET not in str(rejected) + caplog.text


async def test_lost_smtp_ack_waits_for_reconciliation_without_resend(
    tmp_path: Path, clients: tuple[MagicMock, Mock], caplog: pytest.LogCaptureFixture
) -> None:
    _, smtp = clients
    smtp.return_value.send_message.side_effect = smtplib.SMTPServerDisconnected(SECRET)
    smtp.return_value.close.side_effect = OSError(SECRET)
    async with asyncio.timeout(5), Client(imap.server(lambda: NOW)) as client:
        tools = MCP(
            client,
            {"name": "mail", "replay": {"mail_search": "safe", "mail_read": "safe"}},
            tmp_path / "pins",
        )
        await tools.discover()
        model = FakeModel(use("mail_send", **LETTER), "done")
        async with (
            SQLiteStore(tmp_path, Clock()) as store,
            Runtime(
                store, ChatAgent(model, tools.definitions), tools, Policy()
            ) as runtime,
        ):
            await runtime.submit("s", "t", "request", "send it")
            approval = await wait_for_approval(runtime)
            smtp.assert_not_called()
            await runtime.respond(approval, "approve", {"decision": "approve"})
            async with aclosing(runtime.subscribe("s", 0)) as events:
                async for event in events:
                    if (
                        isinstance(event, Event)
                        and event.type == "interaction.requested"
                        and event.data["kind"] == "reconcile"
                    ):
                        reconcile = event.data["id"]
                        break
                else:
                    raise AssertionError("Missing reconciliation request")
            (run,) = (await runtime.snapshot("s")).tool_runs
            assert run["state"] == "UNKNOWN" and run["result"] is None
            assert (
                smtp.return_value.send_message.call_args.args[0]["Message-ID"]
                == f"<{run['execution_id']}@dqx.invalid>"
            )
            await runtime.respond(reconcile, "checked", {"decision": "happened"})
            history = await until_done(runtime)
            assert history[-1].type == "turn.succeeded"
            assert SECRET not in str(history)
    smtp.return_value.send_message.assert_called_once()
    assert SECRET not in caplog.text


async def test_failed_auth_and_dropped_imap_do_not_leak_or_wedge(
    clients: tuple[MagicMock, Mock],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    factory, smtp = clients
    failed = MagicMock()
    failed.login.side_effect = imaplib.IMAP4.abort(SECRET)
    healthy = factory.return_value
    healthy.uid.return_value = ("OK", [b""])
    factory.side_effect = [failed, healthy]
    smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(
        535, SECRET.encode()
    )
    async with Client(imap.server(lambda: NOW)) as server:
        for tool, args in (("mail_search", {}), ("mail_send", LETTER)):
            error = await server.call_tool(tool, args)
            assert error.is_error and SECRET not in str(error)
        assert await call(server, "mail_search") == {"messages": []}
    assert factory.call_count == 2
    smtp.return_value.send_message.assert_not_called()
    assert SECRET not in caplog.text + str(capsys.readouterr())


async def test_password_never_appears_in_successful_results(
    clients: tuple[MagicMock, Mock], caplog: pytest.LogCaptureFixture
) -> None:
    factory, _ = clients
    message = EmailMessage()
    message["Subject"] = "Reply " + SECRET
    message.set_content("An echo " + SECRET)
    message.add_attachment("test", filename=SECRET + ".txt")
    raw = message.as_bytes()
    factory.return_value.uid.side_effect = [
        ("OK", [b"1"]),
        ("OK", [(b"1 (UID 1 BODY[HEADER]", raw)]),
        ("OK", [(b"1 (UID 1 BODY[]", raw)]),
    ]
    async with Client(imap.server(lambda: NOW)) as server:
        found = await call(server, "mail_search")
        message_id = found["messages"][0]["id"]
        read = await call(server, "mail_read", id=message_id)
        assert "An echo" in read["body"] and read["attachments"]
    assert SECRET not in str(found) + str(read) + caplog.text


@pytest.mark.parametrize("subtype", ["plain", "html"])
async def test_inline_continuation_survives_an_attachment_of_the_same_type(
    clients: tuple[MagicMock, Mock], subtype: str
) -> None:
    factory, _ = clients
    message = EmailMessage(policy=policy.SMTP)
    message.set_content("进展更新", subtype=subtype)
    message.add_attachment("不应公开的附件段落", subtype=subtype, filename="notes.txt")
    original = EmailMessage()
    original.set_content("附带的旧邀请")
    message.add_attachment(original)
    continuation = EmailMessage()
    continuation.set_content("面试改到周四", subtype=subtype)
    message.attach(continuation)
    factory.return_value.uid.return_value = (
        "OK",
        [(b"1 (UID 7 BODY[]<0>", message.as_bytes())],
    )
    async with Client(imap.server(lambda: NOW)) as server:
        result = await call(server, "mail_read", id="123:7")
    assert result["body"] == "进展更新\n\n面试改到周四"
    assert not result.get("truncated")
