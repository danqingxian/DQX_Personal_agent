"""Rebuild three reviewed, self-contained bundles from a pinned Go Bot Spaces checkout."""

import argparse
import gzip
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

REVISION = "f96aa3733f7995522e685b5737396ea914eb3015"
APPS = ("money-desk", "habit-tracker", "travel-journal")
HERE = Path(__file__).resolve().parent

# No external URLs, chunks or module preloader in the installed HTML.
BUILD = """import {build} from 'vite';
await build({configFile:false,base:'./',logLevel:'error',build:{
  assetsInlineLimit: 10_000_000, modulePreload:false
}})"""


def adapt(root: Path) -> None:
    for sheet in (root / "src").glob("*.css"):
        css = sheet.read_text(encoding="utf-8").replace(
            '@import "@fontsource-variable/noto-sans-sc";', ""
        )
        sheet.write_text(
            css.replace('"Noto Sans SC Variable"', '"PingFang SC", "Microsoft YaHei"'),
            encoding="utf-8",
        )
    storage = root / "src/storage.mjs"
    storage.write_text(
        storage.read_text(encoding="utf-8").replace("delay = 300,", "delay = 0,")
    )
    if root.name == "travel-journal":
        # Keep the upstream local picker/thumbnail path instead of an upload SDK.
        media = root / "src/media.jsx"
        media.write_text(
            media.read_text(encoding="utf-8").replace(
                "const sdk = window.goBotSpace;",
                "const sdk = window.goBotSpace?.assets && window.goBotSpace;",
            )
        )


def build(root: Path) -> None:
    adapt(root)
    subprocess.run(
        ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=root,
        check=True,
    )
    subprocess.run(
        ["node", "--test", *sorted(root.glob("tests/*.test.mjs"))], cwd=root, check=True
    )
    subprocess.run(["node", "--input-type=module", "-e", BUILD], cwd=root, check=True)
    dist = root / "dist"
    (css,) = (dist / "assets").glob("*.css")
    (script,) = (dist / "assets").glob("*.js")
    if set((dist / "assets").iterdir()) != {css, script}:
        raise ValueError("Expected all assets to be inlined")
    html = (dist / "index.html").read_text(encoding="utf-8")
    code = (
        (HERE / "bridge.js").read_text(encoding="utf-8")
        + "\n"
        + script.read_text(encoding="utf-8")
    )
    html, scripts = re.subn(r"<script [^>]*></script>", "", html)
    html, styles = re.subn(r'<link rel="stylesheet"[^>]*>', "", html)
    if scripts != 1 or styles != 1 or "</script" in code.lower():
        raise ValueError("Unexpected bundle markup")
    html = html.replace(
        "</head>", f"<style>{css.read_text(encoding='utf-8')}</style></head>"
    )
    html = html.replace(
        "</body>", f'<script type="module" nonce="DQX_SCRIPT">{code}</script></body>'
    )
    assets = HERE / "assets"
    notices = assets / "licenses" / root.name
    shutil.copytree(dist / "licenses", notices, dirs_exist_ok=True)
    shutil.copyfile(root / "LICENSE", notices / "LICENSE")
    shutil.copyfile(root / "SOURCE.md", notices / "SOURCE.md")
    shutil.copyfile(root / "node_modules/scheduler/LICENSE", notices / "SCHEDULER.txt")
    (assets / (root.name + ".html.gz")).write_bytes(
        gzip.compress(html.encode(), mtime=0)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    checkout = parser.parse_args().checkout
    # Read committed blobs, never an edited working tree or user configuration.
    archive = subprocess.check_output(
        ["git", "archive", REVISION, *(f"spaces/{name}" for name in APPS)], cwd=checkout
    )
    with tempfile.TemporaryDirectory() as folder:
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(folder, filter="data")
        for name in APPS:
            build(Path(folder) / "spaces" / name)


if __name__ == "__main__":
    main()
