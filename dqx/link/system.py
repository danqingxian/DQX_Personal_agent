"""What differs between macOS, Linux and Windows for a program that keeps running."""

import asyncio
import os
import signal
import sys
from collections.abc import Callable


def on_stop(stop: Callable[[], object]) -> None:
    """Call `stop` on the running loop when the system or the owner ends the program."""
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(number, stop)
        except NotImplementedError:
            # Windows loops have no signal handlers. A plain one runs between
            # bytecodes of the main thread, so hand the call to the loop.
            signal.signal(number, lambda *_: loop.call_soon_threadsafe(stop))


def lock(descriptor: int) -> None:
    """Hold an open file until it is closed. Raises BlockingIOError if another holds it."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise BlockingIOError(*error.args) from None
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
