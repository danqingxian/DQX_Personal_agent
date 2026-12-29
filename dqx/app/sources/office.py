"""Read selected Office XML parts in memory. Never follow a link or calculate a formula."""

import datetime as dt
import hashlib
import re
import zlib
from collections import OrderedDict
from collections.abc import Iterator
from decimal import Decimal, DecimalException
from io import BytesIO
from threading import Lock
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from defusedxml import ElementTree as safe
from openpyxl.styles.numbers import BUILTIN_FORMATS, is_datetime, is_timedelta_format
from openpyxl.utils.cell import column_index_from_string
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel

from .common import Snapshot, SourceError, excerpt

EXTENSIONS = {".xlsx", ".docx"}
_X = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_MIB = 1024 * 1024
_LIMIT = "这份文件展开后过大或过于复杂，请另存需要的几行或几段。"
_INVALID = "无法读取这份文件。请另存为未加密的 XLSX 或 DOCX，再试一次。"


class Reader:
    """Reuse recent excerpts only after the authorized file has been read again."""

    def __init__(self) -> None:
        self._recent: OrderedDict[tuple[str, bytes], Snapshot] = OrderedDict()
        self._lock = Lock()

    def read(self, name: str, raw: bytes) -> Snapshot:
        key = name, hashlib.sha256(raw).digest()
        with self._lock:
            if cached := self._recent.get(key):
                self._recent.move_to_end(key)
                return cached
        # Do not keep raw Office data (including hidden rows) in a memoizer.
        result = document(name, raw)
        with self._lock:
            self._recent[key] = result
            if len(self._recent) > 16:
                self._recent.popitem(last=False)
        return result


def _xml(package: ZipFile, name: str) -> Element:
    if package.getinfo(name).file_size > 4 * _MIB:
        raise SourceError(_LIMIT)
    parser = safe.DefusedXMLParser(encoding="utf-8", forbid_dtd=True)
    with package.open(name) as stream:
        nodes = safe.iterparse(stream, events=("start", "end"), parser=parser)
        depth = 0
        root = None
        for count, (event, node) in enumerate(nodes):
            if count == 0:
                root = node
            depth += 1 if event == "start" else -1
            if depth > 64 or count > 160_000:
                raise SourceError(_LIMIT)
    if root is None:
        raise SourceError(_INVALID)
    return root


def _checked(package: ZipFile) -> None:
    parts = package.infolist()
    if len(parts) > 512 or sum(p.file_size for p in parts) > 16 * _MIB:
        raise SourceError(_LIMIT)
    if len(set(package.namelist())) != len(parts) or any(
        p.flag_bits & 1 or p.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
        for p in parts
    ):
        raise SourceError(_INVALID)
    if any(p.filename.lower().endswith("vbaproject.bin") for p in parts) or any(
        "macroenabled" in part.get("ContentType", "").lower()
        for part in _xml(package, "[Content_Types].xml")
    ):
        raise SourceError("请另存为不含宏的 XLSX 或 DOCX。")


def document(name: str, raw: bytes) -> Snapshot:
    """Return an excerpt of cached visible values or the Word document body."""
    if not name.lower().endswith(tuple(EXTENSIONS)):
        raise SourceError(_INVALID)
    if len(raw) > _MIB:
        raise SourceError("单份文件不能超过 1 MiB，请缩小范围。")
    try:
        with ZipFile(BytesIO(raw)) as package:
            _checked(package)
            parts = (
                _excel(package) if name.lower().endswith(".xlsx") else _word(package)
            )
            text = ""
            # A shared string may appear in many cells. Bound expanded text too.
            for part in parts:
                text += part[: 16001 - len(text)]
                if len(text) > 16000:
                    break
    except SourceError:
        raise
    except (
        BadZipFile,
        ParseError,
        zlib.error,
        OSError,
        EOFError,
        ValueError,
        KeyError,
        IndexError,
        OverflowError,
        NotImplementedError,
        DecimalException,
    ):
        raise SourceError(_INVALID) from None
    if not text.strip():
        raise SourceError(
            "没有可读的正文或可见单元格。请检查内容，或直接粘贴所需文字。"
        )
    return excerpt("document", name, text, truncated=len(text) > 16000)


# Word: walk visible containers only. A blanket search for w:t would also
# collect deleted paragraphs, field instructions, drawings and hidden runs.
_HIDE = {_W + key for key in ("vanish", "webHidden", "specVanish", "hidden", "del")}


def _hidden(props: Element | None) -> bool:
    if props is None:
        return False
    color = props.find(_W + "color")
    if color is not None and color.get(_W + "val", "").lower() == "ffffff":
        return True
    return any(
        flag.tag in _HIDE and flag.get(_W + "val") not in ("0", "false", "off")
        for flag in props
    )


def _word(package: ZipFile) -> Iterator[str]:
    styles: dict[str, Element] = {}
    defaults: dict[str, str] = {}
    if "word/styles.xml" in package.namelist():
        sheet = _xml(package, "word/styles.xml")
        if _hidden(sheet.find(f"{_W}docDefaults/{_W}rPrDefault/{_W}rPr")):
            raise SourceError("此文档默认隐藏正文，请另存需要的段落。")
        styles = {s.get(_W + "styleId", ""): s for s in sheet.findall(_W + "style")}
        defaults = {
            s.get(_W + "type", ""): key
            for key, s in styles.items()
            if s.get(_W + "default") in ("1", "true", "on")
        }

    def invisible(node: Element, kind: str) -> bool:
        props = node.find(_W + kind + "Pr")
        if _hidden(props):
            return True
        ref = node.find(f"{_W}{kind}Pr/{_W}{kind}Style")
        default = {"p": "paragraph", "r": "character", "tbl": "table"}.get(kind, "")
        key = ref.get(_W + "val", "") if ref is not None else defaults.get(default, "")
        for _ in range(32):
            if not key or (style := styles.get(key)) is None:
                return False
            if _hidden(style.find(_W + "rPr")):
                return True
            base = style.find(_W + "basedOn")
            key = base.get(_W + "val", "") if base is not None else ""
        raise SourceError(_LIMIT)

    def read(node: Element) -> str:
        tag = node.tag.removeprefix(_W)
        if tag in {"r", "p", "tr", "tbl"} and invisible(node, tag):
            return ""
        if tag == "r":
            breaks = {_W + "tab": "\t", _W + "br": "\n", _W + "cr": "\n"}
            return "".join(
                (item.text or "") if item.tag == _W + "t" else breaks.get(item.tag, "")
                for item in node
            )
        if tag not in {
            "body",
            "p",
            "tbl",
            "tr",
            "tc",
            "hyperlink",
            "ins",
            "moveTo",
            "sdt",
            "sdtContent",
            "customXml",
            "smartTag",
            "fldSimple",
        }:
            return ""
        if tag == "tr":
            cells = [read(c).strip() for c in node.findall(_W + "tc")]
            return " | ".join(cells) + "\n" if any(cells) else ""
        text = "".join(map(read, node))
        return text + "\n" if tag == "p" and text.strip() else text

    body = _xml(package, "word/document.xml").find(_W + "body")
    if body is None:
        raise SourceError(_INVALID)
    previous = False
    for block in body:
        if text := read(block).strip("\n"):
            yield ("\n" if previous else "") + text
            previous = True


def _white(font: Element) -> bool:
    color = font.find(_X + "color")
    return color is not None and (
        color.get("rgb", "").lower().endswith("ffffff") or color.get("indexed") == "1"
    )


def _rich(item: Element) -> str:
    # Keep text in shared and inline rich strings, excluding phonetic guides.
    return (item.findtext(_X + "t") or "") + "".join(
        run.findtext(_X + "t") or ""
        for run in item.findall(_X + "r")
        if (props := run.find(_X + "rPr")) is None or not _white(props)
    )


def _formats(package: ZipFile) -> list[str]:
    if "xl/styles.xml" not in package.namelist():
        return ["General"]
    styles = _xml(package, "xl/styles.xml")
    formats = dict(BUILTIN_FORMATS)
    for fmt in styles.findall(f"{_X}numFmts/{_X}numFmt"):
        code = fmt.get("formatCode", "")
        if len(code) > 256:
            raise SourceError(_LIMIT)
        formats[int(fmt.attrib["numFmtId"])] = code
    white = {
        i
        for i, font in enumerate(styles.findall(f"{_X}fonts/{_X}font"))
        if _white(font)
    }
    result = []
    for xf in styles.findall(f"{_X}cellXfs/{_X}xf"):
        code = formats.get(int(xf.get("numFmtId", "0")), "General")
        if int(xf.get("fontId", "0")) in white and xf.get("fillId", "0") == "0":
            code = ";;;"
        result.append(code)
    return result or ["General"]


def _number(value: str, code: str, epoch: dt.datetime) -> str:
    number = Decimal(value)
    if not number.is_finite() or abs(number.adjusted()) > 308:
        raise SourceError(_INVALID)
    # A quoted label may replace a number entirely. Do not expose the
    # underlying value if the format lacks a numeric or date placeholder.
    if re.search(r"\[[<>=]", code) or "[white]" in code.lower():
        return ""
    if is_timedelta_format(code):
        return str(from_excel(float(number), epoch, timedelta=True))
    if kind := is_datetime(code.lower()):
        moment = from_excel(float(number), epoch)
        if isinstance(moment, dt.datetime):
            if kind == "date":
                return moment.date().isoformat()
            if kind == "time":
                return moment.time().isoformat()
        return moment.isoformat()
    tokens = re.sub(r'"[^"]*"|\\.|\[[^]]*\]', "", code)
    if not re.search(r"[0#?@]|general", tokens, re.IGNORECASE):
        return ""
    if "%" in tokens:
        return f"{(number * 100).normalize():f}%"
    if re.fullmatch("0{2,16}", code) and value.isdecimal():
        return value.zfill(len(code))
    currency = re.search(r"[¥￥€£₩]|(?<!\[)\$", code)
    return (currency[0] if currency else "") + value


def _value(cell: Element, strings: list[str], code: str, epoch: dt.datetime) -> str:
    kind = cell.get("t", "n")
    raw = cell.findtext(_X + "v") or ""
    sections = code.split(";")
    # Excel permits a deliberately empty format, e.g. ;;; hides all values.
    index = 3
    if kind == "n" and raw:
        if len(raw) > 64:
            raise SourceError(_LIMIT)
        numeric = float(raw)
        index = 2 if numeric == 0 else int(numeric < 0)
    if index < len(sections):
        code = sections[index]
        if not code.strip(' "') or (index == 3 and "@" not in code):
            return ""
    else:
        code = sections[0]
    if kind == "inlineStr" and (item := cell.find(_X + "is")) is not None:
        raw = _rich(item)
    elif raw and kind == "s":
        if not raw.isdecimal():
            raise SourceError(_INVALID)
        raw = strings[int(raw)]
    elif raw and kind == "b":
        raw = {"1": "TRUE", "0": "FALSE"}[raw]
    elif raw and kind == "n":
        raw = _number(raw, code, epoch)
    if cell.find(_X + "f") is not None:
        return raw + "（公式缓存，未重算）" if raw else "（公式尚无缓存，未计算）"
    return raw


def _cells(sheet: Element) -> Iterator[tuple[str, Element, int]]:
    # Read only actual cells. Expanding the declared rectangle would make a
    # two-cell sheet spanning opposite corners allocate billions of entries.
    columns: dict[int, int | None] = {}
    last = 0
    for col in sheet.findall(f"{_X}cols/{_X}col"):
        start, end = int(col.attrib["min"]), int(col.attrib["max"])
        if not last < start <= end <= 16384:
            raise SourceError(_INVALID)
        last = end
        hidden = col.get("hidden") in ("true", "1") or float(col.get("width", "1")) <= 0
        columns.update(
            dict.fromkeys(
                range(start, end + 1), None if hidden else int(col.get("style", "0"))
            )
        )
    defaults = sheet.find(_X + "sheetFormatPr")
    zero = defaults is not None and (
        defaults.get("zeroHeight") in ("1", "true")
        or float(defaults.get("defaultRowHeight", "1")) <= 0
    )
    hide_columns = (
        defaults is not None and float(defaults.get("defaultColWidth", "1")) <= 0
    )
    for row in sheet.findall(f"{_X}sheetData/{_X}row"):
        if (
            row.get("hidden", "1" if zero else "0") in ("1", "true")
            or float(row.get("ht", "1")) <= 0
        ):
            continue
        for cell in row.findall(_X + "c"):
            coordinate = cell.get("r", "")
            match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", coordinate)
            if not match:
                raise SourceError(_INVALID)
            style = columns.get(
                column_index_from_string(match[1]), None if hide_columns else 0
            )
            if style is not None:
                yield match[2], cell, int(cell.get("s", row.get("s", str(style))))


def _excel(package: ZipFile) -> Iterator[str]:
    workbook = _xml(package, "xl/workbook.xml")
    props = workbook.find(_X + "workbookPr")
    mac = props is not None and props.get("date1904") in ("1", "true")
    epoch = MAC_EPOCH if mac else WINDOWS_EPOCH
    paths = {
        rel.attrib["Id"]: rel.attrib["Target"].removeprefix("/xl/")
        for rel in _xml(package, "xl/_rels/workbook.xml.rels")
        if rel.get("Type", "").endswith("/worksheet")
        and rel.get("TargetMode") != "External"
    }
    formats = _formats(package)
    strings = []
    if "xl/sharedStrings.xml" in package.namelist():
        strings = [
            _rich(item)
            for item in _xml(package, "xl/sharedStrings.xml").findall(_X + "si")
        ]
    seen: set[str] = set()
    started = False
    for sheet in workbook.findall(f"{_X}sheets/{_X}sheet"):
        if sheet.get("state", "visible") != "visible":
            continue
        path = paths.pop(sheet.attrib[_REL])
        if path in seen or not re.fullmatch(r"worksheets/[^/]+\.xml", path):
            raise SourceError(_INVALID)
        seen.add(path)
        previous = ""
        for row, cell, style in _cells(_xml(package, "xl/" + path)):
            if not 0 <= style < len(formats):
                raise SourceError(_INVALID)
            value = _value(cell, strings, formats[style], epoch)
            if value.strip():
                if not previous:
                    yield (
                        "\n" if started else ""
                    ) + f"【工作表 · {sheet.attrib['name']}】"
                    started = True
                separator = " | " if row == previous else "\n"
                yield f"{separator}{cell.attrib['r']} · {value}"
                previous = row
