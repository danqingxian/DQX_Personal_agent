"""Round-trip owner-selected file bytes without opening a real calendar, inbox or workbook."""

import base64
import hashlib
import json
import re
from copy import deepcopy
from email import policy
from email.parser import BytesParser
from io import BytesIO
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from dqx.app import items
from dqx.app.pages import compose, handoff
from dqx.app.pages.compose import Data, InvalidPage
from dqx.app.sources import document, office

_ADDRESS = "someone" + "@" + "example.invalid"


@pytest.fixture
def item() -> Data:
    sources = [{"id": "private", "text": "不对外公开的地点"}]
    page = compose.parse(
        json.dumps(
            {
                "title": "求婚计划",
                "summary": "秘密安排",
                "sections": [
                    {
                        "id": "plan",
                        "kind": "note",
                        "title": "准备工作",
                        "rows": [
                            {
                                "id": "flowers_private",
                                "label": "准备花束",
                                "text": "暗号",
                                "tag": "私密",
                                "refs": [
                                    {"source": "private", "quote": "不对外公开的地点"}
                                ],
                            },
                            {"id": "ride", "label": "出发", "text": "还没决定"},
                            {"id": "hidden", "label": "戒指", "text": "不要告诉她"},
                        ],
                    }
                ],
            }
        ),
        sources,
    )
    return {
        "revision": 5,
        "state": {
            "archived": False,
            "goal": "求婚",
            "sources": sources,
            "page": page,
            "choices": {},
            "edits": {},
            "done": [],
            "removed": [],
        },
    }


def _body(kind: str, **overrides: object) -> Data:
    return {
        "format": kind,
        "revision": 5,
        "title": "大阪跨年",
        "rows": [{"id": "flowers_private", "label": "吃饭", "text": "在中之岛见面"}],
        "start": "2026-12-31T19:00",
        "end": "2026-12-31T21:00",
        "timezone": "Asia/Tokyo",
    } | overrides


def _bytes(receipt: Data) -> bytes:
    content = base64.b64decode(receipt["base64"], validate=True)
    assert hashlib.sha256(content).hexdigest() == receipt["sha256"]
    return content


@pytest.mark.parametrize("kind", ["ics", "eml", "xlsx"])
def test_only_final_wording_survives_export_and_dqx_can_read_it(
    item: Data, kind: str
) -> None:
    before = deepcopy(item)
    receipt = handoff.build(item, _body(kind))
    assert item == before
    raw = _bytes(receipt)
    if kind == "xlsx":
        observed = office.document(receipt["filename"], raw)
        with ZipFile(BytesIO(raw)) as package:
            contents = b" ".join(
                package.read(name) for name in package.namelist()
            ).decode()
    else:
        observed = document(receipt["filename"], raw)
        contents = raw.decode()
    assert (
        "大阪跨年" in observed.text
        and "吃饭" in observed.text
        and "中之岛" in observed.text
    )
    all_visible = (
        json.dumps(receipt["preview"], ensure_ascii=False) + observed.text + contents
    )
    for private in (
        "flowers_private",
        "求婚",
        "戒指",
        "花束",
        "暗号",
        "私密",
        "地点",
        "出发",
        "秘密",
    ):
        assert private not in all_visible


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m[1] == "n" else m[1], value)


def test_single_local_event_utf8_folding_and_no_invites(item: Data) -> None:
    title = "大阪🍵," * 22 + "；夜游"
    body = _body(
        "ics",
        title=title,
        rows=[
            {"id": "ride", "label": "集合", "text": "路口,2号楼;南门\\入口"},
            {
                "id": "flowers_private",
                "label": "",
                "text": "晚上吃饭\r\nBEGIN:VALARM\nATTENDEE:无",
            },
        ],
    )
    result = handoff.build(item, body)
    raw = _bytes(result)
    for line in raw.split(b"\r\n"):
        assert len(line) <= 75
        line.decode()
    unfolded = raw.replace(b"\r\n ", b"").decode().split("\r\n")
    assert unfolded.count("BEGIN:VEVENT") == 1 and unfolded.count("END:VEVENT") == 1
    pairs = dict(line.split(":", 1) for line in unfolded if ":" in line)
    assert "BEGIN:VALARM" not in unfolded
    assert not set(pairs) & {"METHOD", "ORGANIZER", "ATTENDEE", "TRIGGER"}
    assert re.fullmatch("urn:uuid:[a-f0-9-]{36}", pairs["UID"])
    assert _unescape(pairs["SUMMARY"]) == result["preview"]["title"] == title
    assert _unescape(pairs["DESCRIPTION"]) == result["preview"]["body"]
    assert (
        pairs["DTSTART"] == "20261231T100000Z" and pairs["DTEND"] == "20261231T120000Z"
    )
    assert result["preview"]["start_utc"] == "2026-12-31T10:00:00Z"


@pytest.mark.parametrize("start", ["2026-03-08T02:30", "2026-11-01T01:30"])
def test_ambiguous_or_missing_wall_time_requires_a_new_choice(
    item: Data, start: str
) -> None:
    with pytest.raises(InvalidPage, match="时钟"):
        handoff.build(item, _body("ics", timezone="America/New_York", start=start))


def test_each_endpoint_uses_its_own_offset_across_dst(item: Data) -> None:
    event = handoff.build(
        item,
        _body(
            "ics",
            timezone="America/New_York",
            start="2026-03-08T01:30",
            end="2026-03-08T03:30",
        ),
    )
    assert event["preview"]["start_utc"] == "2026-03-08T06:30:00Z"
    assert event["preview"]["end_utc"] == "2026-03-08T07:30:00Z"


@pytest.mark.parametrize("address", ["", _ADDRESS])
def test_unsent_mime_has_no_identity_and_exact_body(item: Data, address: str) -> None:
    request = _body(
        "eml",
        title="出发时间🚆" * 18,
        to=address,
        rows=[
            {"id": "flowers_private", "text": "今晚吃饭。"},
            {"id": "ride", "label": "集合", "text": "先到车站\n再过桥。"},
        ],
    )
    result = handoff.build(item, request)
    message = BytesParser(policy=policy.default).parsebytes(_bytes(result))
    assert str(message.get("To", "")) == result["preview"]["to"] == address
    assert message["X-Unsent"] == "1" and message["Subject"] == request["title"]
    assert not set(message.keys()) & {
        "From",
        "Sender",
        "Cc",
        "Bcc",
        "Message-ID",
        "Date",
        "Reply-To",
    }
    assert message.get_content_type() == "text/plain" and not message.is_multipart()
    assert message.get_content().replace("\r\n", "\n") == result["preview"]["body"]
    assert result["preview"]["body"] == "今晚吃饭。\n\n集合\n先到车站\n再过桥。"


def test_excel_rows_are_literal_and_in_selection_order(item: Data) -> None:
    result = handoff.build(
        item,
        _body(
            "xlsx",
            title="=1+1",
            rows=[
                {"id": "ride", "label": "001", "text": "=SUM(2,3)"},
                {"id": "flowers_private", "label": "#N/A", "text": "+44 123\n@乘车"},
            ],
        ),
    )
    content = _bytes(result)
    workbook = load_workbook(BytesIO(content), data_only=False)
    sheet = workbook["DQX"]
    assert workbook.sheetnames == ["DQX"]
    assert sheet["A1"].value == result["preview"]["title"] == "=1+1"
    assert list(sheet.values)[2:] == [
        (r["label"], r["text"]) for r in result["preview"]["rows"]
    ]
    for row in sheet.iter_rows():
        for cell in row:
            if cell.value:
                assert cell.data_type == "s" and not cell.hyperlink
    with ZipFile(BytesIO(content)) as package:
        assert not any("externalLinks" in name for name in package.namelist())
        assert "creator" not in package.read("docProps/core.xml").decode()
    assert "公式" not in office.document(result["filename"], content).text


@pytest.mark.parametrize(
    "bad",
    [
        _body("ics", timezone="No/SuchPlace"),
        _body("ics", start="2026-12-31T22:00"),
        _body("ics", title="吃饭\r\nATTENDEE:其他人"),
        _body("eml", to=_ADDRESS + "\nCc: " + _ADDRESS),
        _body("eml", to=_ADDRESS + "," + _ADDRESS),
        _body("eml", title="草稿\nBcc: " + _ADDRESS),
        _body("eml", title="=?UTF-8?Q?different?="),
        _body("xlsx", rows=[{"id": "ride", "text": "\x02不可读"}]),
        _body("xlsx", rows=[]),
        _body("ics", rows=[{"id": "ride", "text": ""}]),
        _body("xlsx", rows=[{"id": "deleted", "label": "一项"}]),
        _body("xlsx", rows=[{"id": "ride", "text": "去程"}] * 2),
    ],
)
def test_bad_headers_dates_or_selection_never_generate_a_file(
    item: Data, bad: Data
) -> None:
    with pytest.raises(InvalidPage):
        handoff.build(item, bad)


def test_current_active_revision_is_required(item: Data) -> None:
    with pytest.raises(items.Conflict):
        handoff.build(item, _body("eml", revision=4))
    item["state"]["archived"] = True
    with pytest.raises(InvalidPage):
        handoff.build(item, _body("ics"))
