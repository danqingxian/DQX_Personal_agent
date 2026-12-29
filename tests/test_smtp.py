import asyncio
import smtplib
import socket
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from dqx.hands.tools import SMTP, Tools
from dqx.runtime.types import Replay, ToolCall
from tests.smtp import Sink

MAIL = SMTP("localhost", 2525, "sender@localhost")


def email(key: str) -> ToolCall:
    args = {"to": "inbox@localhost", "subject": "Follow-up", "body": "你好"}
    return ToolCall(key, "turn", "call", "send_email", args, Replay.NEVER)


async def test_message_id_survives_retry_but_sink_counts_every_copy(
    tmp_path: Path,
) -> None:
    sink = Sink()
    async with httpx.AsyncClient(trust_env=False) as http:
        tools = Tools(http, tmp_path, MAIL)
        assert tools.replay("send_email") == Replay.NEVER
        for key in ("first", "first", "second"):
            sender, receiver = socket.socketpair()
            reader, writer = await asyncio.open_connection(sock=receiver)
            with patch("socket.create_connection", return_value=sender):
                result, _ = await asyncio.gather(
                    tools.start(email(key)), sink.handle(reader, writer)
                )
            assert not result.is_error
    first, duplicate, second = sink.deliveries
    assert first == duplicate != second


async def test_unconfirmed_delivery_is_not_a_known_failure(tmp_path: Path) -> None:
    async with httpx.AsyncClient(trust_env=False) as http:
        with patch("smtplib.SMTP") as smtp:
            assert (await Tools(http, tmp_path).start(email("first"))).is_error
            smtp.assert_not_called()
            tools = Tools(http, tmp_path, MAIL)
            smtp.return_value.send_message.side_effect = (
                smtplib.SMTPServerDisconnected()
            )
            with pytest.raises(RuntimeError, match="unconfirmed"):
                await tools.start(email("first"))
            smtp.return_value.send_message.side_effect = smtplib.SMTPDataError(
                554, b"rejected"
            )
            assert (await tools.start(email("second"))).is_error
