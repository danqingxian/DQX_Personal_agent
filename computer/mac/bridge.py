"""Codex's `dqx` MCP server: a pipe between Codex and the Mac program.

Codex starts this as a stdio MCP server (`python -I bridge.py <socket> <bot> <token>`). It
connects to the program's unix socket, says which bot's adapter started it, and then copies
lines both ways, so the program answers `tools/list` and `tools/call` and sees
cancellations as they are. It ends when either side closes. Run by path with `-I`, so it
imports nothing from the folder it lives in and works from any directory.
"""

import json
import socket
import sys
import threading


def main() -> None:
    path, bot, token = sys.argv[1:4]
    program = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    program.connect(path)
    program.sendall(json.dumps({"bot": bot, "token": token}).encode() + b"\n")

    def up() -> None:
        for line in sys.stdin.buffer:
            program.sendall(line)
        # Codex closed our stdin: tell the program, which then closes its end.
        program.shutdown(socket.SHUT_WR)

    threading.Thread(target=up, daemon=True).start()
    with program.makefile("rb") as down:
        for line in down:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
