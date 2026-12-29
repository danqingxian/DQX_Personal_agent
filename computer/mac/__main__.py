"""`python -m computer.mac run | pair <uri> | forget`

The Mac app starts `run` as a child and reads one JSON status line from it per change.
`pair` and `forget` print one message for the owner on stdout and exit 1 when they did not
work. Any of them exits 1 at once while another holds this Mac's folder; `run` then says
`busy`. Logs go to stderr.
"""

import argparse
import asyncio
import json
import logging
import sys
import time

from dqx.link.system import on_stop

from . import native, windows
from .program import TOOLS, Busy, Home, PairingFailed, Program, default_home


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m computer.mac")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="serve DQX until revoked")
    pair = commands.add_parser("pair", help="pair with the DQX in a dqx://pair URI")
    pair.add_argument("uri")
    commands.add_parser(
        "forget", help="ask DQX to revoke this Mac, then delete the key"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    home = Home(default_home())
    home.prepare()
    return asyncio.run(_command(args, home))


async def _command(args: argparse.Namespace, home: Home) -> int:
    main = asyncio.current_task()
    assert main is not None
    on_stop(main.cancel)
    serving = args.command == "run"
    local = {"darwin": native, "win32": windows}.get(sys.platform)
    program = Program(
        home,
        _status if serving else lambda _: None,
        now=time.time,
        tools={**TOOLS, **local.native_tools()} if local else TOOLS,
        name="Windows 电脑" if local is windows else "Mac",
    )
    try:
        if serving:
            await program.run()
            # Unpaired or revoked: stay up, so the app keeps showing why, until it
            # stops this program to pair or forget.
            await asyncio.Event().wait()
        elif args.command == "pair":
            uri = sys.stdin.read(4096).strip() if args.uri == "-" else args.uri
            await program.pair(uri)
            print("配对好了。")
        else:
            if await program.forget():
                print("已经断开：DQX 不再认这台电脑，本机的密钥也删了。")
            else:
                print(
                    "本机的密钥删了，但 DQX 这次没确认。"
                    "DQX 的电脑列表里要是还有这台电脑，也把它删掉。"
                )
    except PairingFailed as error:
        print(error)
        return 1
    except Busy as error:
        if serving:
            _status("busy")
        print(error, file=sys.stderr if serving else sys.stdout)
        return 1
    except asyncio.CancelledError:
        # SIGTERM from the app: everything this program started has been stopped.
        return 0
    return 0


def _status(status: str) -> None:
    # A pipe is block-buffered; the app needs each line as it happens.
    print(json.dumps({"status": status}), flush=True)


if __name__ == "__main__":
    sys.exit(main())
