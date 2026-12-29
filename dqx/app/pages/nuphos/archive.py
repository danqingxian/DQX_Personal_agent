"""Read one manifest, never extract or execute bundled assets.

Copyright 2026 Zeabur Inc. (Apache-2.0). Adapted for DQX from Nuphos
bot-import/archive.ts and manifest.ts. See packages/ORIGIN.md.
"""

import io
import json
import re
import stat
import struct
import unicodedata
import zipfile
import zlib

from .common import BundleError, Data

_MANIFEST = "manifest.json"
_MANIFEST_BYTES = 5 * 1024 * 1024
_ENTRIES = 10_000
_FORBIDDEN_PART = re.compile(
    r"^(?:(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)|\.env|\.git$|node_modules$)",
    re.IGNORECASE,
)
_FORBIDDEN_FILE = re.compile(
    r"(?:private.*key|\.(?:zip|tar|tgz|gz|7z|rar|pem|key))$", re.IGNORECASE
)


def normalized(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def bundle_path(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value.encode("utf-16-le")) > 1024
        or re.search(r"[\\:\x00-\x1f\x7f-\x9f]", value)
        or any(
            not part or part.endswith((".", " ")) or _FORBIDDEN_PART.match(part)
            for part in value.split("/")
        )
        or _FORBIDDEN_FILE.search(value)
    ):
        raise BundleError("包内含无效或不允许的路径。")
    return value


def _read_zip(raw: bytes) -> tuple[bytes, set[str]]:
    # ZipFile creates a Python object per directory entry while opening.
    if raw.count(b"PK\x01\x02") > _ENTRIES:
        raise BundleError("压缩包条目超过一万项。")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        seen: set[str] = set()
        names: set[str] = set()
        expanded = 0
        for entry in archive.infolist():
            path = bundle_path(entry.orig_filename.removesuffix("/"))
            name = normalized(path)
            if name in seen:
                raise BundleError("压缩包内有重复路径。")
            seen.add(name)
            expanded += entry.file_size
            if (
                entry.flag_bits & ~0x080E
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(entry.external_attr >> 16)
                not in (0, stat.S_IFREG, stat.S_IFDIR)
                or (entry.is_dir() and entry.file_size)
            ):
                raise BundleError("请使用未加密的标准 ZIP 文件，包内不要包含链接。")
            if (
                entry.file_size > 25 * 1024 * 1024
                or entry.file_size > max(1, entry.compress_size) * 100
                or expanded > 500 * 1024 * 1024
                or (path == _MANIFEST and entry.file_size > _MANIFEST_BYTES)
            ):
                raise BundleError("压缩包大小或压缩率超过上限。")
            if not entry.is_dir():
                names.add(path)
        if _MANIFEST not in names:
            raise BundleError("ZIP 根目录需要 manifest.json。")
        # No avatar, working file or skill content participates in a preview.
        return archive.read(_MANIFEST), names


def _unique_json(pairs: list[tuple[str, object]]) -> Data:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise BundleError("JSON 对象中存在重名字段。")
    return obj


def read(payload: bytes | str | Data) -> tuple[Data, bytes, set[str] | None]:
    """Return parsed manifest, digest input, and optional ZIP member inventory."""
    try:
        if isinstance(payload, dict):
            payload = json.dumps(
                payload,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if not isinstance(payload, bytes) or len(payload) > 100_000_000:
            raise BundleError("请提供 JSON 或不超过 100 MB 的 ZIP。")
        manifest, names = (
            _read_zip(payload) if payload.startswith(b"PK") else (payload, None)
        )
        if len(manifest) > _MANIFEST_BYTES:
            raise BundleError("manifest.json 超过 5 MiB。")
        data = json.loads(manifest.decode("utf-8-sig"), object_pairs_hook=_unique_json)
        if not isinstance(data, dict):
            raise BundleError("manifest.json 顶层必须是对象。")
        # Also reject unpaired surrogates and non-finite JSON numeric values.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return data, payload, names
    except BundleError:
        raise
    except (
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
        EOFError,
        OSError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        struct.error,
        zlib.error,
        NotImplementedError,
    ):
        raise BundleError("无法读取该包，请检查 UTF-8 JSON 或 ZIP 是否完整。") from None


def check_references(bots: list[Data], names: set[str]) -> None:
    required = {_MANIFEST}
    directories: set[str] = set()
    for bot in bots:
        if "avatar" in bot:
            required.add(bot["avatar"])
        required.update(item["path"] for item in bot.get("files", []))
        for skill in bot.get("skills", []):
            directories.add(skill["directory"])
            required.add(skill["directory"] + "/SKILL.md")
    if not required <= names:
        raise BundleError("ZIP 缺少清单中声明的文件。")
    for name in names - required:
        parts = name.split("/")
        if not any("/".join(parts[:n]) in directories for n in range(1, len(parts))):
            raise BundleError("ZIP 中有清单未声明的文件。")
