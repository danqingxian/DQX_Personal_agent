"""A controllable clock shared by recovery and timeline scenarios."""

from dataclasses import dataclass
from math import isfinite


@dataclass
class Clock:
    time: float

    def now(self) -> float:
        return self.time

    def advance_to(self, when: float) -> None:
        if not isfinite(when) or when < self.time:
            raise ValueError("Expected a finite non-decreasing timeline")
        self.time = when
