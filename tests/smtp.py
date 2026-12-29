"""A counting SMTP receiver. The driver owns the listener and outlives the worker."""

import asyncio
from email.parser import BytesHeaderParser


class Sink:
    def __init__(self) -> None:
        self.deliveries: list[str] = []

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writer.write(b"220 sink ready\r\n")
        try:
            while line := await reader.readline():
                command = line.split()[0].upper()
                if command == b"QUIT":
                    writer.write(b"221 bye\r\n")
                    break
                if command == b"DATA":
                    writer.write(b"354 go ahead\r\n")
                    await writer.drain()
                    raw = await reader.readuntil(b"\r\n.\r\n")
                    message_id = BytesHeaderParser().parsebytes(raw)["Message-ID"]
                    assert message_id
                    self.deliveries.append(message_id)
                writer.write(b"250 OK\r\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
