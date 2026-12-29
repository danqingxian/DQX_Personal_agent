"""Text-only project snapshots. Never unpack an agent's output over the original."""

import asyncio
import base64
import difflib
import io
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath

from .compose import Data, InvalidPage, string
from .engineering_example import SAMPLE

type Files = dict[str, str]
_SKIP = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    ".cache",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "__macosx",
    ".ds_store",
    "node_modules",
    ".idea",
    ".vscode",
    ".codex",
    ".dsh",
    ".claude",
    ".cursor",
    "dist",
    "build",
    "target",
    "coverage",
    ".next",
    ".turbo",
}
_PRIVATE = {
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".ssh",
    ".aws",
    "credentials.json",
    "auth.json",
    "id_rsa",
    "id_ed25519",
    "secrets.json",
    ".gitconfig",
    ".git-credentials",
    ".envrc",
}
_SENSITIVE = re.compile(
    r"(?i:bearer\s+[\w.+/=-]{12,}|\btoken=['\"]?[\w.+/=-]{14,})|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)|(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w.-]{15,}|"
    r"(?i:\b(?:api[_-]?key|access[_-]?token|secret|password|authorization)['\"]?\s*[:=]\s*['\"]?(?:bearer )?[^\s'\"\n]{14,})"
)
_MAX_FILES = 1200
_MIB = 1024**2


def clean(text: str, limit: int) -> str:
    value = re.sub(r"\x1b\[[\d;]*[A-Za-z]", "", text)
    return _SENSITIVE.sub("〔已隐藏〕", value.replace(str(Path.home()), "~"))[:limit]


def agent_summary(text: object, root: Path, prompt: str) -> str:
    """Keep only a bounded final report suitable for sharing with the owner."""
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("工程助手没有交回可供复核的摘要。")
    if prompt.strip() == text.strip() or (len(prompt) > 50 and prompt in text):
        raise RuntimeError("工程助手没有交回可供复核的摘要。")
    text = re.sub(
        r"(?s)```.*?(?:```|\Z)", "〔代码块已隐藏〕", text.replace(str(root), ".")
    )
    if re.search(
        r"(?i)(?:[/\\](?:Users|home|tmp|private|var|Volumes)[/\\]|~[/\\]|"
        r"Bearer\s|api[_-]?key|password|secret|token\s*[:=]|\bsk-|[a-z0-9_-]{32,}|"
        r"<(?:think|reasoning)|[\x00-\x08\x0b-\x1f])",
        text,
    ):
        return "助手的报告可能包含私人信息，已隐藏。请核对实际改动与验收结果。"
    return clean(text.strip(), 1600)


def _include(name: str) -> bool:
    parts = name.split("/")
    if (
        len(name) > 400
        or "\\" in name
        or ":" in name
        or len(parts) > 35
        or any(part in {"", ".", ".."} or len(part.encode()) > 240 for part in parts)
        or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in name)
    ):
        raise InvalidPage("工程中有无效文件名。请用普通相对路径。")
    names = {p.casefold() for p in parts}
    if names & _SKIP:
        return False
    if names & _PRIVATE or any(
        n.startswith(".env") or n.endswith((".key", ".pem", ".p12", ".pfx"))
        for n in names
    ):
        raise InvalidPage("工程可能含本机配置或私密文件。去掉后再试。")
    return True


def _add(files: Files, normalized: set[str], name: str, raw: bytes) -> None:
    key = unicodedata.normalize("NFC", name).casefold()
    if len(files) >= _MAX_FILES or len(raw) > _MIB:
        raise InvalidPage("请缩到 1200 份文件以内，每份不超过 1 MiB。")
    if key in normalized:
        raise InvalidPage("工程里有同名文件，含大小写或字符等价的名字。请改名后再试。")
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise InvalidPage("当前只接收 UTF-8 文本项目，请先移出二进制文件。") from exc
    if "\0" in text or _SENSITIVE.search(text) or _SENSITIVE.search(name):
        raise InvalidPage("工程可能含私密信息或二进制文件。请先移除。")
    files[name] = text
    normalized.add(key)


def load(cmd: Data) -> tuple[Files, int]:
    if cmd.get("example") is True and "zip" not in cmd:
        return SAMPLE.copy(), 0
    source = string(cmd.get("zip"), 8 * _MIB)
    files: Files = {}
    seen: set[str] = set()
    skipped = 0
    size = 0
    try:
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(source, validate=True))) as z:
            if len(z.infolist()) > 10000:
                raise InvalidPage("压缩包条目过多。请只选需要的代码。")
            for entry in z.infolist():
                if entry.is_dir():
                    continue
                if not _include(entry.orig_filename):
                    skipped += 1
                    continue
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (
                    mode not in {0, stat.S_IFREG}
                    or entry.flag_bits & 1
                    or entry.compress_type
                    not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                ):
                    raise InvalidPage("请选择普通 ZIP 文件，移除软链接与加密文件。")
                size += entry.file_size
                if size > 12 * _MIB or entry.file_size > _MIB:
                    raise InvalidPage("解压后最多 12 MiB，单个文本文件最多 1 MiB。")
                _add(files, seen, entry.orig_filename, z.read(entry))
    except InvalidPage:
        raise
    except (
        ValueError,
        RuntimeError,
        OSError,
        EOFError,
        zipfile.BadZipFile,
        NotImplementedError,
    ) as exc:
        raise InvalidPage("这个 ZIP 读不出来。请重新导出。") from exc
    if not files:
        raise InvalidPage("压缩包里没有能交付的文件。")
    # Finder usually adds the chosen folder as a wrapper.
    roots = {name.split("/")[0] for name in files}
    if len(roots) == 1 and all("/" in k for k in files):
        files = {k.split("/", 1)[1]: v for k, v in files.items()}
    if any(str(parent) in files for k in files for parent in PurePosixPath(k).parents):
        raise InvalidPage("同一个路径不能既是文件又是文件夹。")
    return files, skipped


def archive(files: Files) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, text in sorted(files.items()):
            z.writestr(name, text)
    return output.getvalue()


def unpack(raw: bytes) -> Files:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        return {f.filename: z.read(f).decode() for f in z.infolist()}


def materialize(root: Path, files: Files) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


def collect(root: Path) -> Files:
    if root.is_symlink() or not root.is_dir():
        raise InvalidPage("没有找到工作副本。")
    files: Files = {}
    seen: set[str] = set()
    size = 0
    for folder, dirs, names in os.walk(root, followlinks=False):
        here = Path(folder)
        for sub in list(dirs):
            if (here / sub).is_symlink():
                raise InvalidPage("工程含有目录链接，不能交付。")
            if not _include((here / sub).relative_to(root).as_posix()):
                dirs.remove(sub)
        for name in names:
            path = here / name
            key = path.relative_to(root).as_posix()
            if not _include(key):
                continue
            meta = path.lstat()
            size += meta.st_size
            if (
                not stat.S_ISREG(meta.st_mode)
                or meta.st_nlink != 1
                or meta.st_size > _MIB
                or size > 12 * _MIB
            ):
                raise InvalidPage("工作副本包含链接、特殊文件或超过了大小限制。")
            _add(files, seen, key, path.read_bytes())
    if not files:
        raise InvalidPage("工作副本没有留下可交付的文件。")
    return files


def diff(before: Files, after: Files) -> list[Data]:
    out = []
    remaining = 180000
    for name in sorted(before.keys() | after.keys()):
        if before.get(name) == after.get(name):
            continue
        kind = (
            "added"
            if name not in before
            else "removed"
            if name not in after
            else "changed"
        )
        old, new = before.get(name, ""), after.get(name, "")
        if remaining < 1 or max(len(old), len(new)) > 250000:
            preview = "文件太长，未完整展示。"
        else:
            lines = difflib.unified_diff(
                old.splitlines(keepends=True),
                new.splitlines(keepends=True),
                name,
                name,
                n=3,
            )
            full = "\n".join(line.rstrip("\n") for line in lines)
            length = min(remaining, 20000)
            preview = full[:length] + (
                "\n… 差异过长，显示到这里。" if len(full) > length else ""
            )
            remaining -= len(preview)
        out.append({"path": name, "kind": kind, "diff": preview})
    return out


def _testfile(name: str, suite: str) -> bool:
    p = PurePosixPath(name)
    if suite == "python":
        return p.name.startswith("test") and p.suffix == ".py"
    return p.suffix in {".js", ".cjs", ".mjs"} and (
        "test" in p.parts
        or p.stem == "test"
        or p.stem.endswith((".test", "-test", "_test"))
    )


def sandbox(root: Path) -> list[str]:
    # Node resolves the real path of test modules by statting each ancestor.
    # The parent is a per-job scratch directory. Grant metadata for that one
    # directory, never listing access or a subpath grant for its other files.
    rules = """(version 1)
(deny default)
(allow process-exec process-fork sysctl-read)
(allow file-read* (subpath "/System") (subpath "/usr/bin") (subpath "/usr/lib") (subpath "/usr/share") (subpath "/bin") (subpath "/Library/Developer/CommandLineTools") (subpath "/opt/homebrew/Cellar") (subpath "/opt/homebrew/opt") (subpath "/opt/homebrew/bin") (literal "/opt/homebrew/etc/openssl@3/openssl.cnf") (subpath "/usr/local/bin") (subpath "/Applications/Xcode.app/Contents/Developer") (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom") (literal "/"))
(allow file-write* (literal "/dev/null"))
(allow file-read* file-write* (subpath (param "WORK")))
(allow file-read-metadata (literal (param "WORK_PARENT")) (literal "/private") (literal "/private/tmp") (literal "/Library") (literal "/Library/Developer") (literal "/usr"))
"""
    return [
        "/usr/bin/sandbox-exec",
        "-D",
        f"WORK={root}",
        "-D",
        f"WORK_PARENT={root.parent}",
        "-p",
        rules,
    ]


async def verify(before: Files, after: Files, suite: str) -> tuple[str, str]:
    """Run the owner's fixed acceptance command on a new copy, not the agent's shell."""
    if suite == "none":
        return "none", "主人没有指定验收命令。"
    tests = [k for k in before if _testfile(k, suite)]
    if any(before[k] != after.get(k) for k in tests):
        return "fail", "原项目的验收测试被修改或移除，请让工程助手保留原测试后重做。"
    if sys.platform != "darwin" or not await asyncio.to_thread(
        Path("/usr/bin/sandbox-exec").is_file
    ):
        return "fail", "本机没有支持的隔离验收环境。"
    if suite == "python":
        cli = await asyncio.to_thread(
            lambda: next(
                (
                    s
                    for s in (
                        "/Library/Developer/CommandLineTools/usr/bin/python3",
                        "/Applications/Xcode.app/Contents/Developer/usr/bin/python3",
                    )
                    if os.path.isfile(s)
                ),
                None,
            )
        )
        args = ["-B", "-m", "unittest", "discover"]
    else:
        cli = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
        args = ["--test"]
    if not cli:
        return "fail", "本机没有找到对应的 Python 或 Node 运行环境。"
    with tempfile.TemporaryDirectory(prefix="dqx-verify-", dir="/private/tmp") as tmp:
        root = Path(tmp)
        await asyncio.to_thread(materialize, root, after)

        proc = await asyncio.create_subprocess_exec(
            *sandbox(root),
            cli,
            *args,
            cwd=root,
            env={
                "HOME": str(root),
                "TMPDIR": str(root),
                "PATH": "/usr/bin:/bin",
                "LANG": "en_US.UTF-8",
            },
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        raw = bytearray()
        try:
            assert proc.stdout
            async with asyncio.timeout(45):
                while block := await proc.stdout.read(8192):
                    raw.extend(block)
                    if len(raw) > 100000:
                        return "fail", "验收输出超过限制。"
                code = await proc.wait()
        except TimeoutError:
            return "fail", "验收超过 45 秒，已停止。"
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    text = clean(raw.decode(errors="replace").replace(str(root), "."), 6000)
    ran = re.search(
        r"Ran [1-9]\d* tests? in " if suite == "python" else r"pass [1-9]\d*",
        text,
    )
    if not code and not ran:
        return "fail", "没有读到执行过测试的记录。\n" + text
    return ("fail" if code else "pass"), text
