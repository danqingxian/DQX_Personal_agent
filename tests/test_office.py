"""Office material reads, grant reuse and refreshes. All files are synthetic."""

import datetime as dt
import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Font
from openpyxl.utils.datetime import MAC_EPOCH

from dqx.app.pages import files as uploads
from dqx.app.pages.follow import Follower
from dqx.app.pages.materials import Materials
from dqx.app.sources import SourceError, office
from dqx.app.sources.office import document
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests import pages


def prices(amount: int = 680, private: str = "仅内部可见") -> bytes:
    book = Workbook()
    book.epoch = MAC_EPOCH
    sheet = book.active
    assert sheet is not None
    sheet.title = "跨年晚餐"
    sheet.append(["餐厅", "人均", "回扣", "日期", "优惠率"])
    sheet.append(["澄海", amount, private, dt.date(2026, 12, 31), 0.135])
    sheet["E2"].number_format = "0.0%"
    sheet.column_dimensions["C"].hidden = True
    sheet["A3"] = private
    sheet.row_dimensions[3].hidden = True
    sheet["B4"] = private
    sheet["B4"].number_format = ";;;"
    sheet["D4"] = "=SUM(B2:B3)"
    sheet["E4"] = private
    sheet["E4"].font = Font(color="FFFFFF")
    sheet["F4"] = 81234567
    sheet["F4"].number_format = '"不显示"'
    sheet["G4"] = private
    sheet["G4"].number_format = '0;0;0;"已隐藏"'
    sheet["A5"] = 38
    sheet["A5"].number_format = "0000"
    sheet["A2"].comment = Comment(private, "测试")
    sheet["A2"].hyperlink = "https://example.test/never-open"
    sheet["XFD1048576"] = "边角单元格"
    for state in ("hidden", "veryHidden"):
        hidden = book.create_sheet("隐藏工作表" + state)
        hidden.sheet_state = state
        hidden["A1"] = private
    data = BytesIO()
    book.save(data)
    return data.getvalue()


def test_only_visible_cells_can_change_the_excerpt() -> None:
    view = document("报价.XLSX", prices())
    assert "跨年晚餐" in view.text and "澄海" in view.text
    assert "0038" in view.text and "81234567" not in view.text
    assert "2026-12-31" in view.text and "13.5%" in view.text
    assert "边角单元格" in view.text and not view.truncated
    assert "未计算" in view.text and "SUM" not in view.text
    assert not view.links and "never-open" not in view.text
    assert "隐藏工作表" not in view.text and "仅内部可见" not in view.text
    assert view.digest == document("报价.XLSX", prices(private="改了底价")).digest
    assert view.digest != document("报价.XLSX", prices(790)).digest


def package(parts: dict[str, str]) -> bytes:
    data = BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        for path, text in parts.items():
            archive.writestr(path, text)
    return data.getvalue()


def test_cached_value_is_labelled_without_opening_hidden_sheets() -> None:
    # The hidden worksheet is deliberately unreadable. Parsing all sheets and
    # filtering the final result would break this otherwise useful quote.
    x = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    file = package(
        {
            "xl/workbook.xml": f"""<workbook xmlns="{x}" xmlns:r="{rel}"><sheets>
          <sheet name="公开报价" r:id="first"/>
          <sheet name="未开放" state="hidden" r:id="other"/>
        </sheets></workbook>""",
            "xl/_rels/workbook.xml.rels": f"""<Relationships>
          <Relationship Id="first" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>
          <Relationship Id="other" Type="{rel}/worksheet" Target="worksheets/sheet2.xml"/>
        </Relationships>""",
            "xl/sharedStrings.xml": f"""<sst xmlns="{x}">
          <si><r><t>到手</t></r><r><t>价</t></r><rPh><t>旁注</t></rPh></si>
          <si><t>未使用的内容</t></si>
        </sst>""",
            "xl/worksheets/sheet1.xml": f"""<worksheet xmlns="{x}"><sheetData>
          <row r="1"><c t="s" r="A1"><v>0</v></c>
          <c r="B1"><f>未开放!A1+20</f><v>690</v></c></row>
        </sheetData></worksheet>""",
            "xl/worksheets/sheet2.xml": "<unreadable",
        }
    )
    text = document("团购.xlsx", file).text
    assert "到手价" in text and "690" in text and "未重算" in text
    assert all(part not in text for part in ("未开放", "旁注", "未使用的内容", "+20"))


WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def letter(body: str, hidden: str = "内部批注") -> bytes:
    return package(
        {
            "word/document.xml": f"""<w:document xmlns:w="{WORD}"><w:body>
        <w:p><w:r><w:t>{body}</w:t></w:r>
        <w:hyperlink><w:r><w:t>入口</w:t></w:r></w:hyperlink>
        <w:r><w:instrText>{hidden}</w:instrText></w:r>
        <w:r><w:rPr><w:vanish/></w:rPr><w:t>{hidden}</w:t></w:r>
        <w:r><w:rPr><w:rStyle w:val="Internal"/></w:rPr><w:t>{hidden}</w:t></w:r>
        <w:del><w:r><w:t>{hidden}</w:t></w:r></w:del>
        <w:ins><w:r><w:br/><w:t>预约待确认</w:t></w:r></w:ins></w:p>
        <w:tbl><w:tr><w:tc><w:p><w:r><w:t>时间</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>18:30</w:t></w:r></w:p></w:tc></w:tr>
        <w:tr><w:trPr><w:hidden/></w:trPr><w:tc><w:p><w:r><w:t>{hidden}</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
        </w:body></w:document>""",
            "word/styles.xml": f"""<w:styles xmlns:w="{WORD}">
        <w:style w:styleId="Base"><w:rPr><w:vanish/></w:rPr></w:style>
        <w:style w:styleId="Internal"><w:basedOn w:val="Base"/></w:style></w:styles>""",
            "word/header1.xml": hidden,
            "word/comments.xml": hidden,
            "word/_rels/document.xml.rels": "https://example.test/ignored",
        }
    )


async def test_word_keeps_body_and_table_order_only(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(0)) as store:
        await pages.initialize(store)
        materials = Materials(store)
        name = "来信.docx"
        source = await pages.upload(store, name, letter("东门"))
        assert [
            f["name"] for f in await store.transaction(uploads.listing, read=True)
        ] == [name]
        first = await materials.preview(source)
        assert first["text"] == "东门入口\n预约待确认\n时间 | 18:30"
        assert first["digest"] == document(name, letter("东门", "私密的改动")).digest
        await pages.replace(store, source, letter("南门"))
        assert first["digest"] != (await materials.preview(source))["digest"]
        long = document(name, letter("茶" * 18000))
        assert long.truncated and len(long.text) == 16000


async def test_repeat_checks_reuse_excerpts_but_recheck_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parse = Mock(wraps=office.document)
    monkeypatch.setattr(office, "document", parse)
    async with SQLiteStore(tmp_path, Clock(0)) as store:
        await pages.initialize(store)
        files = Materials(store)
        source = await pages.upload(store, "合同.docx", letter("东门"))
        first = await files.preview(source)
        assert await files.observe(first) == first and parse.call_count == 1
        for i in range(16):
            await pages.replace(store, source, letter(f"入口 {i}"))
            assert (await files.observe(first))["digest"] != first["digest"]
        await pages.replace(store, source, letter("东门"))
        assert await files.observe(first) == first and parse.call_count == 18
        await uploads.change(store, "DELETE", source["ref"], {"request_id": "delete"})
        with pytest.raises(SourceError):
            await files.observe(first)


def test_invalid_oversize_or_active_content_never_returns_partial_text() -> None:
    for data in [
        b"broken",
        b"\x00" * (1024 * 1024 + 1),
        package({"word/document.xml": "<broken>"}),
        package({"word/document.xml": " " * (4 * 1024 * 1024 + 1)}),
        package({"word/document.xml": "<a>" * 80 + "</a>" * 80}),
    ]:
        with pytest.raises(SourceError):
            document("来信.docx", data)


def test_package_limits_are_applied_before_expanding_the_body() -> None:
    visible = f'<w:document xmlns:w="{WORD}"><w:body><w:p><w:r><w:t>正文</w:t></w:r></w:p></w:body></w:document>'
    for data, reason in [
        ({"word/document.xml": "<!DOCTYPE document>" + visible}, "无法读取"),
        ({"word/document.xml": visible, "word/vbaProject.bin": "x"}, "宏"),
        ({"word/document.xml": visible, "image": "0" * (16 * 1024 * 1024)}, "过大"),
        ({**{str(i): "" for i in range(512)}, "word/document.xml": visible}, "过大"),
    ]:
        with pytest.raises(SourceError, match=reason):
            document("来信.docx", package(data))


async def test_follow_an_uploaded_sheet_after_replacement(tmp_path: Path) -> None:
    """A change in a hidden column must not call the model."""
    prompts = []

    class Writer:
        def write(self, prompt: str) -> str:
            prompts.append(prompt)
            price = "790" if "B2 · 790" in prompt else "680"
            result = {
                "title": "跨年晚餐",
                "summary": "两位",
                "sections": [
                    {
                        "id": "quote",
                        "kind": "note",
                        "title": "报价",
                        "rows": [{"id": "cost", "text": "每位 " + price + " 元"}],
                    }
                ],
            }
            return json.dumps(result)

    clock = Clock(100)
    async with SQLiteStore(tmp_path, clock) as store:
        files = Materials(store)
        library = pages.library(await pages.initialize(store), Writer().write)
        runtime = library.runtime
        source = await pages.upload(store, "报价.xlsx", prices())
        watcher = Follower(store, runtime, files)
        await library.act(
            None,
            {
                "request_id": "start",
                "goal": "看晚餐报价",
                "watch": True,
                "sources": [source],
            },
        )
        (queued,) = (await store.snapshot("pages")).turns
        await runtime._execute(queued)
        (first,) = (await library.snapshot())["pages"]
        assert len(prompts) == 1 and "680" in prompts[0]
        assert "仅内部可见" not in prompts[0] and source["ref"] not in prompts[0]
        await pages.replace(store, source, prices(private="新底价"))
        clock.advance_to(first["due"])
        await watcher.poll()
        assert not (await store.snapshot("pages")).turns
        (current,) = (await library.snapshot())["pages"]
        await pages.replace(store, source, prices(790))
        clock.advance_to(current["due"])
        await watcher.poll()
        (update,) = (await store.snapshot("pages")).turns
        await runtime._execute(update)
        (changed,) = (await library.snapshot())["pages"]
        assert len(prompts) == 2 and "790" in prompts[1]
        assert changed["unread"] and "790" in changed["changes"][0]["after"]
        await pages.replace(store, source, b"unfinished save")
        clock.advance_to(changed["due"])
        await watcher.poll()
        (failed,) = (await library.snapshot())["pages"]
        assert failed["status"] == "error" and "XLSX" in failed["error"]
        assert failed["sources"] == changed["sources"]
        assert len(prompts) == 2 and not (await store.snapshot("pages")).turns
        # A replacement is eligible immediately, even within the error backoff.
        await pages.replace(store, source, prices(790))
        await watcher.poll()
        (restored,) = (await library.snapshot())["pages"]
        assert restored["status"] == "ready" and not await store.open_turns()
        await pages.replace(store, source, prices())
        await watcher.poll()
        (retry,) = await store.open_turns()
        await runtime._execute(retry)
        (recovered,) = (await library.snapshot())["pages"]
        assert (
            recovered["status"] == "ready" and "680" in recovered["changes"][0]["after"]
        )
        assert len(prompts) == 3
