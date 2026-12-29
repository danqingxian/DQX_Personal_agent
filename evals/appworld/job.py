"""What one agent process is asked to do. Written once, read again after a restart."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from .tools import system


@dataclass(frozen=True)
class Job:
    arm: str
    world: str
    model: str
    steps: int
    verify: bool = False
    # DQX only: how a success claim is checked. "freeze" stops at the first one.
    review: str = "accept"
    # DQX only: a fork outlives the lease of the process it was copied from.
    clock_ahead: float = 0

    @property
    def system(self) -> str:
        return system(self.verify)

    def save(self, folder: Path) -> None:
        (folder / "job.json").write_text(json.dumps(asdict(self)))

    @classmethod
    def load(cls, folder: Path) -> "Job":
        return cls(**json.loads((folder / "job.json").read_text()))
