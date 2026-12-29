"""Start DQX with one command: settle what a first run lacks, then serve."""

import asyncio
import getpass
import hashlib
import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import Callable, MutableMapping
from contextlib import suppress
from pathlib import Path

from .main import serve

ROOT = Path(__file__).resolve().parents[2]
SAVED = "service.env"
DEFAULTS = {
    "DQX_HOST": "localhost",
    "DQX_PORT": "8787",
    "DQX_MODEL": "deepseek-flash",
    "DQX_MODEL_BASE_URL": "https://api.deepseek.com/anthropic",
    # A stranger's first key should not be able to run up an open-ended bill.
    "DQX_DAILY_USD": "2",
}


def home(environ: MutableMapping[str, str]) -> Path:
    """Where this installation keeps its data and its saved settings."""
    return Path(environ.get("DQX_DATA_DIR") or Path.home() / ".local/share/dqx")


def read(path: Path) -> dict[str, str]:
    """The non-empty NAME=value lines of a settings file, or nothing if it is absent."""
    if not path.exists():
        return {}
    pairs = (
        line.partition("=")
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    return {name.strip(): value.strip() for name, _, value in pairs if value.strip()}


def settle(
    folder: Path, environ: MutableMapping[str, str], ask: Callable[[], str]
) -> str | None:
    """Give `environ` every required setting, saving the ones this run had to create.

    Returns the new access token when one was created; only its digest is saved.
    """
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / SAVED
    saved = read(path)

    def missing(name: str) -> bool:
        return not environ.get(name, "").strip() and name not in saved

    new = {name: value for name, value in DEFAULTS.items() if missing(name)}
    if missing("DQX_MODEL_API_KEY"):
        new["DQX_MODEL_API_KEY"] = ask()
    token = None
    if missing("DQX_TOKEN_SHA256"):
        token = secrets.token_urlsafe(24)
        new["DQX_TOKEN_SHA256"] = hashlib.sha256(token.encode()).hexdigest()
    if new:
        saved |= new
        path.touch(mode=0o600)
        path.chmod(0o600)
        path.write_text(
            "".join(f"{name}={value}\n" for name, value in saved.items()),
            encoding="utf-8",
        )
    # The environment wins, so a service manager's own settings are never overridden.
    for name, value in {"DQX_DATA_DIR": str(folder), **saved}.items():
        if not environ.get(name, "").strip():
            environ[name] = value
    return token


def stale(web: Path) -> bool:
    """Whether the built page is missing or older than the sources it came from."""
    built = web / "dist" / "index.html"
    if not built.is_file():
        return True
    sources = [web / "index.html", web / "package-lock.json", *(web / "src").rglob("*")]
    since = built.stat().st_mtime
    return any(path.stat().st_mtime > since for path in sources if path.exists())


def page(environ: MutableMapping[str, str], root: Path = ROOT) -> None:
    """Point DQX at its built page, building it when missing or behind the checkout."""
    if environ.get("DQX_WEB_DIR"):
        return
    web = root / "web"
    if stale(web):
        npm = shutil.which("npm")
        if npm is None:
            raise SystemExit("构建页面需要先装 Node.js。")
        print("正在构建页面（约一分钟）……", flush=True)
        for command in (["ci", "--no-audit", "--no-fund"], ["run", "build"]):
            subprocess.run([npm, "--prefix", str(web), *command], check=True)
    environ["DQX_WEB_DIR"] = str(web / "dist")


def _ask() -> str:
    if not sys.stdin.isatty():
        raise SystemExit("没有模型密钥：设置环境变量 DQX_MODEL_API_KEY 后再启动。")
    key = getpass.getpass(
        "DeepSeek API key（platform.deepseek.com 申请，粘贴时不显示）："
    ).strip()
    if not key:
        raise SystemExit("没有输入密钥。")
    return key


def main() -> None:
    folder = home(os.environ)
    token = settle(folder, os.environ, _ask)
    page(os.environ)
    address = f"http://{os.environ['DQX_HOST']}:{os.environ['DQX_PORT']}"
    # Flushed so a service log shows the address before the server's own lines.
    print(f"DQX 在 {address}", flush=True)
    if token:
        print(
            f"访问令牌：{token}\n"
            "只显示这一次，请存进密码管理器。"
            f"忘了就删掉 {folder / SAVED} 里 DQX_TOKEN_SHA256 那一行，再启动会换一个。",
            flush=True,
        )
    with suppress(KeyboardInterrupt):
        asyncio.run(serve())
