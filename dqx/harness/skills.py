import asyncio
from pathlib import Path
from typing import Any

import yaml

from dqx.runtime.types import Replay, ToolCall, ToolOutcome


class Skills:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.paths: dict[str, Path] = {}
        self.index = ""
        self.definitions: list[dict[str, Any]] = [
            {
                "name": "load_skill",
                "description": "Read instructions for one indexed skill by name.",
                "input_schema": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "powers": [],
            }
        ]

    def load_index(self) -> None:
        lines = []
        paths = {}
        for path in sorted(self.root.glob("*/SKILL.md")):
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError("Skill must be inside its directory")
            with path.open(encoding="utf-8") as file:
                if file.readline().rstrip("\n") != "---":
                    raise ValueError("Missing skill metadata")
                header = []
                for line in file:
                    if line.rstrip("\n") == "---":
                        break
                    header.append(line)
                else:
                    raise ValueError("Unterminated skill metadata")
            metadata = yaml.safe_load("".join(header))
            if not isinstance(metadata, dict):
                raise TypeError("Invalid skill metadata")
            name, description = metadata.get("name"), metadata.get("description")
            if (
                name != path.parent.name
                or not isinstance(description, str)
                or not description.strip()
            ):
                raise ValueError("Expected directory name and a description")
            paths[name] = path
            lines.append(f"- {name} — {description.strip()}")
        self.paths = paths
        self.index = (
            "Available skills (use load_skill)\n" + "\n".join(lines) if lines else ""
        )

    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        name = call.arguments.get("name")
        if not isinstance(name, str) or name not in self.paths:
            return ToolOutcome("Unknown skill", True)
        try:
            document = await asyncio.to_thread(
                self.paths[name].read_text, encoding="utf-8"
            )
        except OSError:
            return ToolOutcome("Skill unavailable", True)
        return ToolOutcome(document.split("\n---\n", 1)[-1].strip())
