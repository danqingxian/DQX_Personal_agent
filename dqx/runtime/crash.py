import os
import signal
import sys
from itertools import count

_hits = count(1)
# The exit code of a process killed at a crash point, as its parent sees it.
KILLED = int(signal.SIGTERM) if sys.platform == "win32" else -signal.SIGKILL


def crashpoint(name: str) -> None:
    point, _, hit = os.getenv("DQX_CRASH_AT", "").partition(":")
    if point == name and next(_hits) == int(hit or "1"):
        if sys.platform == "win32":
            # TerminateProcess: no handler, finally block or flush runs, like SIGKILL.
            os.kill(os.getpid(), signal.SIGTERM)
            return
        os.kill(os.getpid(), signal.SIGKILL)
        # SIGKILL may still be pending when a worker thread returns from kill.
        while True:
            signal.pause()
