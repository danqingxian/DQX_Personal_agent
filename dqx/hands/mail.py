import smtplib
from contextlib import closing
from dataclasses import dataclass
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage

from dqx.runtime.crash import crashpoint
from dqx.runtime.types import ToolCall, ToolOutcome


@dataclass(frozen=True)
class SMTP:
    host: str
    port: int
    sender: str

    def send(self, call: ToolCall) -> ToolOutcome:
        args = call.arguments
        message = EmailMessage()
        try:
            recipient = Address(addr_spec=args["to"])
            if not recipient.domain:
                raise ValueError("Missing recipient domain")
            message["From"] = self.sender
            message["To"] = recipient
            message["Subject"] = args["subject"]
            message["Message-ID"] = f"<{call.execution_id}@dqx.invalid>"
            message.set_content(args["body"])
            smtp = smtplib.SMTP(
                self.host, self.port, local_hostname="dqx.invalid", timeout=10
            )
        except (ValueError, MessageError, OSError) as exc:
            return ToolOutcome(f"Cannot prepare email: {type(exc).__name__}", True)

        with closing(smtp):
            try:
                smtp.send_message(
                    message, from_addr=self.sender, to_addrs=[recipient.addr_spec]
                )
            except (
                smtplib.SMTPResponseException,
                smtplib.SMTPRecipientsRefused,
                smtplib.SMTPNotSupportedError,
            ):
                return ToolOutcome("SMTP rejected the email", True)
            except OSError:
                # The server may have accepted DATA before the connection broke.
                raise RuntimeError("SMTP delivery unconfirmed") from None
            crashpoint("tool.executing")
        return ToolOutcome(f"Sent {message['Message-ID']}")
