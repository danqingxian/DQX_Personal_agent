"""Scan tracked sources without printing the matched data."""

import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

OCTET = r"(?:25[0-5]|2[0-4]\d|[01]?\d?\d)"
RULES = {
    "IPv4": re.compile(rf"(?<![\d.]){OCTET}(?:\.{OCTET}){{3}}(?!\.\d|\d)"),
    "email": re.compile(r"[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}\b"),
    "key": re.compile(
        r"\b(?:sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)[\w-]{16,}"
        r"|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"
        r"|(?i:(?:api[_-]?key|access[_-]?token|secret|password)['\"]?\s*[:=]\s*['\"]?[\w+/.=-]{20,})"
    ),
}


def findings(data: str) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(data.splitlines(), 1):
        for name, pattern in RULES.items():
            if pattern.search(line):
                yield number, name


def main() -> int:
    failed = False
    for raw in sys.stdin.buffer.read().split(b"\0"):
        if not raw:
            continue
        path = Path(os.fsdecode(raw))
        if path.is_symlink() or not path.is_file():
            continue
        for number, name in findings(path.read_text(errors="replace")):
            print(f"{path}:{number}: possible {name}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
