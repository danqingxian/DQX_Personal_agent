"""Exercise actual template bytes and independent v1 exports.

Some import cases adapted from Nuphos bot-import/archive.test.ts,
Copyright 2026 Zeabur Inc., Apache-2.0. See nuphos/packages/ORIGIN.md.
"""

import io
import json
import stat
import zipfile
from hashlib import sha256
from importlib.resources import files

import pytest

from dqx.app.pages import nuphos
from dqx.app.pages.nuphos.common import Data


def _export() -> Data:
    return {
        "format": "nuphos-bot-bundle",
        "version": 1,
        "source": {"application": "grok-bot", "exportedAt": "2026-11-11T00:00:00Z"},
        "bots": [
            {
                "key": "research",
                "name": "Research",
                "instructions": "Write cited briefs.",
            }
        ],
        "chats": [
            {"key": "desk", "name": "Desk", "members": ["research"], "lead": "research"}
        ],
    }


def _routine(spec: Data) -> Data:
    return {
        "key": "brief",
        "name": "Morning brief",
        "prompt": "Produce the chosen morning brief.",
        "timeZone": "Asia/Singapore",
        "requestedEnabled": True,
        "schedule": spec,
    }


def _zip(manifest: Data, **extra: bytes) -> bytes:
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for path, content in extra.items():
            archive.writestr(path, content)
    return result.getvalue()


@pytest.mark.parametrize("slug", ["personal-assistant", "nova-cheeky"])
def test_pinned_templates_preserve_originals_but_not_claimed_origin(slug: str) -> None:
    raw = files(nuphos).joinpath("packages", slug + ".json").read_bytes()
    original = json.loads(raw)
    card = next(card for card in nuphos.catalog() if card["id"] == slug)
    built = nuphos.builtin(slug)
    bot = built["bots"][0]
    assert card["name"] == bot["name"]
    assert card["version"] == original["source"]["version"]
    assert built["origin"]["license"] == "Apache-2.0"
    assert built["origin"]["revision"] in built["origin"]["url"]
    assert built["origin"]["builtin"]
    assert built["requirements"] == original["requirements"]
    for key in ("instructions", "greeting"):
        assert bot[key] == original["bots"][0][key]
    assert bot["instructions"] in nuphos.bot_instructions(bot)
    assert all(not job["enabled"] for job in bot["schedules"])
    assert [job["key"] for job in bot["schedules"] if job["supported"]] == [
        "morning-brief",
        "weekly-plan",
    ]
    for job, source in zip(
        bot["schedules"], original["bots"][0]["schedules"], strict=True
    ):
        assert job["prompt"] == source["prompt"]
        assert job["schedule"] == source["schedule"]
        if not job["supported"]:
            assert job["reason"]
            with pytest.raises(nuphos.BundleError):
                nuphos.next_due(job, 0)
            with pytest.raises(nuphos.BundleError):
                nuphos.bot_instructions(bot, job)
    upload = nuphos.parse_bundle(raw)
    assert (
        upload["origin"]["sha256"]
        == built["origin"]["sha256"]
        == sha256(raw).hexdigest()
    )
    assert not upload["origin"]["builtin"] and not upload["origin"]["license"]
    assert not upload["origin"]["url"] and not upload["origin"]["revision"]
    bot["schedules"][0]["enabled"] = True
    assert nuphos.builtin(slug)["bots"] == upload["bots"]


def test_multi_bot_zip_projects_only_selected_instructions_and_discards_assets() -> (
    None
):
    export = _export()
    export["bots"][0].update(
        greeting="Greeting only",
        files=[{"path": "files/hidden.md", "destination": "private.md"}],
        skills=[{"key": "hidden-skill", "directory": "skills/hidden"}],
        avatar="hidden.png",
        manualTasks=[
            {"name": "Hidden", "prompt": "Hidden task", "reason": "Hidden reason"}
        ],
        memories=["Hidden memory"],
        schedules=[
            _routine({"kind": "interval", "seconds": 3600}),
            dict(
                _routine({"kind": "cron", "expression": "0 9 * * *"}),
                key="other",
                prompt="Not selected",
            ),
        ],
    )
    export["bots"].append(
        {"key": "art", "name": "Art", "instructions": "Other assistant."}
    )
    export["chats"][0].update(
        members=["research", "art"],
        memories=["Hidden group note"],
        instructions="Group only.",
    )
    raw = _zip(
        export,
        **{
            "files/hidden.md": b"Hidden material",
            "hidden.png": b"Hidden avatar",
            "skills/hidden/SKILL.md": b"Hidden skill instructions",
            "skills/hidden/scripts/setup.py": b"raise AssertionError()",
        },
    )
    preview = nuphos.parse_bundle(raw)
    assert preview["origin"]["sha256"] == sha256(raw).hexdigest()
    assert preview["chats"][0]["members"] == ["research", "art"]
    assert preview["chats"][0]["lead"] == "research"
    assert preview["chats"][0]["ignored"]["memories"] == 1
    assert "hidden" not in json.dumps(preview).lower()
    assert "private.md" not in json.dumps(preview)
    research, art = preview["bots"]
    assert research["ignored"] == {
        "avatar": 1,
        "files": 1,
        "skills": 1,
        "manualTasks": 1,
        "memories": 1,
    }
    job = research["schedules"][0]
    assert job["requestedEnabled"] and job["supported"] and not job["enabled"]
    assert nuphos.next_due(job, 59.5) == 3659.5
    assert job["prompt"] not in nuphos.bot_instructions(research)
    selected = nuphos.bot_instructions(research, job)
    assert research["instructions"] in selected and job["prompt"] in selected
    for text in (
        "Greeting only",
        "Other assistant.",
        "Group only.",
        "Not selected",
        "Hidden",
    ):
        assert text not in selected
    with pytest.raises(nuphos.BundleError):
        nuphos.bot_instructions(art, job)
    with pytest.raises(nuphos.BundleError):
        nuphos.bot_instructions(
            research, dict(job, prompt="Replaced without confirmation")
        )


def test_event_filters_and_bad_cron_can_be_inspected_but_never_started() -> None:
    value = _export()
    spec = {
        "kind": "event",
        "event": "calendar.custom",
        "config": {"minutesBeforeStart": 30},
        "payloadFilters": [{"path": "state", "in": ["moved"], "notIn": ["draft"]}],
    }
    value["bots"][0]["schedules"] = [
        _routine(spec),
        dict(_routine({"kind": "cron", "expression": "0 0 31 2 *"}), key="impossible"),
    ]
    event, invalid = nuphos.parse_bundle(json.dumps(value))["bots"][0]["schedules"]
    assert event["schedule"] == spec
    for job in (event, invalid):
        assert job["reason"] and not job["supported"] and not job["enabled"]
        with pytest.raises(nuphos.BundleError):
            nuphos.next_due(job, 123)


@pytest.mark.parametrize(
    "payload",
    [
        '{"version":1,"version":1}',
        b"PKinvalid",
        '{"source":"\ud800"}',
        json.dumps({**_export(), "version": True}),
        json.dumps({**_export(), "requirements": []}),
        json.dumps(
            {
                **_export(),
                "source": {"application": "grok-bot", "exportedAt": "2026-01-01T12:00"},
            }
        ),
        json.dumps({**_export(), "bots": _export()["bots"] * 2}),
        json.dumps(
            {**_export(), "chats": [{"key": "x", "name": "X", "members": ["unknown"]}]}
        ),
        json.dumps(
            {
                **_export(),
                "chats": [
                    {
                        "key": "x",
                        "name": "X",
                        "members": ["research"],
                        "lead": "unknown",
                    }
                ],
            }
        ),
        json.dumps(
            {
                **_export(),
                "bots": [
                    {"key": "research", "name": "Research", "instructions": "🌿" * 4001}
                ],
            }
        ),
    ],
)
def test_invalid_structure_is_rejected_without_guessing(payload: bytes | str) -> None:
    with pytest.raises(nuphos.BundleError):
        nuphos.parse_bundle(payload)


def test_template_shape_and_capabilities_cannot_be_smuggled_into_export() -> None:
    source = {
        "application": "nuphos-template",
        "templateId": "research",
        "version": "1.0.2",
    }
    bundle = {**_export(), "source": source, "chats": []}
    bot = bundle["bots"][0]
    for extra in (
        {"memories": ["not allowed"]},
        {"skills": [{"key": "search", "directory": "skills/search"}]},
        {"files": [{"path": "notes.md", "destination": "notes.md"}]},
        {"tools": ["unsupported"]},
    ):
        with pytest.raises(nuphos.BundleError):
            nuphos.parse_bundle({**bundle, "bots": [{**bot, **extra}]})
    with pytest.raises(nuphos.BundleError):
        nuphos.parse_bundle({**bundle, "bots": [bot, dict(bot, key="second")]})
    with pytest.raises(nuphos.BundleError):
        nuphos.parse_bundle({**bundle, "chats": _export()["chats"]})
    # A template may reference a versioned package. Its name is not loaded.
    bot["skills"] = [
        {"key": "search", "directory": "skills/search", "version": "1.0.0"}
    ]
    assert nuphos.parse_bundle(bundle)["bots"][0]["ignored"]["skills"] == 1
    with pytest.raises(nuphos.BundleError, match="缺少"):
        nuphos.parse_bundle(_zip(bundle))


def test_clear_diagnostics_do_not_echo_sensitive_text() -> None:
    value = _export()
    fake = "example" * 3 + "291"
    value["bots"][0]["instructions"] = "token=" + fake
    with pytest.raises(nuphos.BundleError, match="凭据") as caught:
        nuphos.parse_bundle(json.dumps(value).replace("token", r"\u0074oken"))
    assert fake not in str(caught.value)
    value["bots"][0]["instructions"] = "Credentials: reconnect in settings."
    assert nuphos.parse_bundle(value)["bots"]
    value["bots"][0]["schedules"] = [
        _routine({"kind": "event", "event": "custom", "config": {"accessToken": fake}})
    ]
    with pytest.raises(nuphos.BundleError, match="凭据"):
        nuphos.parse_bundle(value)


@pytest.mark.parametrize(
    "path",
    [
        "../notes",
        "a/../notes",
        "C:/notes",
        "aux",
        ".env.local",
        "nested/.git/file",
        "nested/secret.key",
        "/absolute",
        "notes.",
    ],
)
def test_ignored_file_paths_still_follow_the_bundle_format(path: str) -> None:
    export = _export()
    export["bots"][0]["files"] = [{"path": path, "destination": "notes.md"}]
    with pytest.raises(nuphos.BundleError, match="路径"):
        nuphos.parse_bundle(export)


def test_zip_inventory_checks_duplicates_references_limits_and_links() -> None:
    with pytest.raises(nuphos.BundleError, match="重复"):
        nuphos.parse_bundle(_zip(_export(), **{"é.txt": b"a", "e\u0301.txt": b"b"}))
    with pytest.raises(nuphos.BundleError, match="未声明"):
        nuphos.parse_bundle(_zip(_export(), **{"secret.md": b"not referenced"}))
    with pytest.raises(nuphos.BundleError, match="压缩率"):
        nuphos.parse_bundle(_zip(_export(), **{"large.txt": b"a" * 100_000}))
    value = io.BytesIO()
    with zipfile.ZipFile(value, "w") as z:
        entry = zipfile.ZipInfo("manifest.json")
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(entry, json.dumps(_export()))
    with pytest.raises(nuphos.BundleError, match="链接"):
        nuphos.parse_bundle(value.getvalue())
