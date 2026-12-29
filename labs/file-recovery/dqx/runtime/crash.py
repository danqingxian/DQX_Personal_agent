import os
import signal
from itertools import count

_hits = count(1)


def crashpoint(name: str) -> None:
    point, _, hit = os.getenv("DQX_CRASH_AT", "").partition(":")
    if point == name and next(_hits) == int(hit or "1"):
        os.kill(os.getpid(), signal.SIGKILL)
        # SIGKILL may still be pending when a worker thread returns from kill.
        while True:
            signal.pause()
