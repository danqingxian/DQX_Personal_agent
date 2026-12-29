"""Project an editable result. A choice is a local calculation, never an order."""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
from uuid import uuid4

from . import receipts, split
from .compose import Data, InvalidPage, string, validate


def index(page: Data) -> dict[str, tuple[Data, Data]]:
    return {r["id"]: (s, r) for s in page.get("sections", []) for r in s["rows"]}


def _picks(state: Data) -> set[str]:
    return {
        state["choices"].get(s["id"], s["pick"])
        for s in state.get("page", {}).get("sections", [])
        if s["kind"] == "choice"
    }


def _text(row: Data, picks: set[str]) -> str:
    if "when" not in row:
        return row["text"]
    selected = picks.intersection(row["when"])
    if len(selected) != 1:
        raise InvalidPage("无法确定这一行对应哪个选项。")
    return row["when"][selected.pop()]


def _content(row: Data, picks: set[str]) -> Data:
    # A lock protects the entire visible offer, including its cost. The
    # selected option and completion checkbox remain independent controls.
    return {
        **{k: row[k] for k in ("label", "tag", "amount", "unit") if k in row},
        "text": _text(row, picks),
    }


def _suggestion(current: Data, edit: Data) -> str:
    mine = edit.copy()
    base = mine.pop("base")
    if current == base or current == mine:
        return ""
    if current["text"] and current == {**mine, "text": current["text"]}:
        return current["text"]
    suggestion = _body(current)
    if "amount" in mine and "amount" not in current:
        suggestion += " · 采纳会移除此项金额"
    if mine["text"] and not current["text"]:
        suggestion += " · 正文留空"
    return suggestion


def view(state: Data) -> Data:
    page = deepcopy(state.get("page", {}))
    sections = page.get("sections", [])
    picks = _picks(state)
    amounts: dict[str, Decimal] = {}
    pairs = index(page)
    links: dict[str, list[str]] = {}
    for key, (_, row) in pairs.items():
        rule = row.get("when", {})
        if rule:
            row["dependsOn"] = pairs[next(iter(rule))][0]["id"]
            for option in rule:
                links.setdefault(option, []).append(key)
        current = _content(row, picks)
        row.pop("when", None)
        edit = state["edits"].get(key)
        row.update(
            text=current["text"],
            selected=key in picks,
            done=key in state["done"],
            locked=bool(edit),
        )
        if edit:
            if suggestion := _suggestion(current, edit):
                row["suggestion"] = suggestion
            row.pop("amount", None)
            row.pop("unit", None)
            row.update(_content(edit, picks), refs=[])
        if key in picks and "amount" in row:
            unit = row["unit"]
            amounts[unit] = amounts.get(unit, Decimal(0)) + Decimal(str(row["amount"]))
    for key, (_, row) in pairs.items():
        row["affects"] = links.get(key, [])
    if page.get("split"):
        split.update_message(page["split"], pairs)
    receipts.review_letters(state, sections)
    for part in sections:
        part.pop("pick", None)
    return {
        "title": page.get("title", state["goal"][:32]),
        "summary": page.get("summary", ""),
        "sections": sections,
        **receipts.display(page, state.get("sources", [])),
        **(
            {"split": page["split"]}
            if page.get("split")
            and page.get("basis") == receipts.basis(state["sources"])
            else {}
        ),
        **({"intro": state["intro"].copy()} if state.get("intro") else {}),
        "totals": [{"amount": float(v), "unit": u} for u, v in amounts.items()],
    }


def _migrate(choices: Data, fresh: dict[str, tuple[Data, Data]]) -> Data:
    # Section IDs are model-authored. Only the owner-picked row tells us
    # which group should carry the choice in the next version.
    moved: Data = {}
    for key in choices.values():
        if key not in fresh or fresh[key][0]["kind"] != "choice":
            raise InvalidPage(
                "新版缺少你选过的选项，已保留原版。请先改选或要求保留该项。"
            )
        group = fresh[key][0]["id"]
        if group in moved:
            raise InvalidPage(
                "新版将你的多个选择合到同一组，已保留原版。请要求分开显示。"
            )
        moved[group] = key
    return moved


def _ids(section: Data) -> list[str]:
    return [r["id"] for r in section["rows"]]


def _match_sections(old: dict[str, Data], new: dict[str, Data]) -> dict[str, str]:
    # A model may renumber the whole page. Trust surviving siblings only
    # when they link two groups one-to-one, never across splits or merges.
    origin = {row: key for key, section in old.items() for row in _ids(section)}
    parents = {
        key: {origin[row] for row in _ids(section) if row in origin}
        for key, section in new.items()
    }
    counts = Counter(parent for group in parents.values() for parent in group)
    matches: dict[str, str] = {}
    for key, group in parents.items():
        if len(group) == 1:
            parent = group.pop()
            if counts[parent] == 1:
                matches[key] = parent
    for key in new.keys() & old.keys():
        if key not in matches and key not in matches.values():
            matches[key] = key
    return matches


def _preserve(
    state: Data, sections: list[Data], fresh: dict[str, tuple[Data, Data]]
) -> None:
    protected = state["edits"].keys() | set(state["done"])
    if not protected:
        return
    old = {s["id"]: s for s in state["page"]["sections"]}
    new = {s["id"]: s for s in sections}
    parents = {prior: new[key] for key, prior in _match_sections(old, new).items()}
    groups = [set(_ids(s)) for s in sections if s["kind"] == "choice"]
    picks = _picks(state)
    for position, part in enumerate(state["page"]["sections"]):
        siblings = _ids(part)
        parent = parents.get(part["id"])
        for offset, row in enumerate(part["rows"]):
            key = row["id"]
            if key not in protected:
                continue
            if key in fresh:
                if part["kind"] != fresh[key][0]["kind"]:
                    raise InvalidPage("保留的条目不能变成别的类型。")
                continue
            if part["kind"] == "choice":
                raise InvalidPage("新版不能删除手动标注的选项。")
            if parent is None:
                parent = {**part, "rows": []}
                sections.insert(position, parent)
            if parent["kind"] != part["kind"]:
                raise InvalidPage("保留的内容与新分组发生冲突。")
            kept = deepcopy(row)
            kept["refs"] = []
            if "when" in row and set(row["when"]) not in groups:
                # Freeze the last *visible* wording, never the old default.
                kept["text"] = _text(row, picks)
                del kept["when"]
            if key.startswith("pay_") and state["page"].get("split"):
                kept["tag"] = "上版已勾选 · 本次请重新核对"
            elif key not in state["edits"] and not kept["tag"]:
                kept["tag"] = "上版保留"
            # A paragraph must precede its closing, even after a group rename.
            target = parent["rows"]
            following = set(siblings[offset + 1 :])
            at = next(
                (i for i, r in enumerate(target) if r["id"] in following), len(target)
            )
            target.insert(at, kept)


def merge(state: Data, incoming: Data) -> None:
    """Install an entire draft and remapped choices together or change neither."""
    candidate = deepcopy(incoming)
    sections = candidate["sections"]
    removed = set(state["removed"])
    for part in sections:
        kept = [r for r in part["rows"] if r["id"] not in removed]
        if part["kind"] == "choice" and len(kept) != len(part["rows"]):
            raise InvalidPage("新版把已经移除的条目用作选项，已保留原版。")
        part["rows"] = kept
    fresh = index(candidate)
    choices = _migrate(state["choices"], fresh)
    _preserve(state, sections, fresh)
    candidate["sections"] = [s for s in sections if s["rows"]]
    validate(candidate["sections"])
    intro = state.get("intro", {})
    for key in ("title", "summary"):
        if intro.get("lock" + key.title()):
            prior = state["page"][key]
            if candidate[key] != prior:
                intro["suggested" + key.title()] = candidate[key]
            else:
                intro.pop("suggested" + key.title(), None)
            candidate[key] = prior
    state.update(page=candidate, choices=choices)


def _find(state: Data, key: object) -> tuple[Data, Data]:
    if not isinstance(key, str) or not (pair := index(state["page"]).get(key)):
        raise InvalidPage("这一项已经变化，请看最新版本。")
    return pair


def operate(state: Data, cmd: Data) -> str:
    if not state.get("page"):
        raise InvalidPage("还没有可以编辑的版本。")
    action = cmd["action"]
    if action == "reconcile":
        split.reconcile(state)
        return "你已确认旧款，按当前原表结算。"
    if action == "intro":
        if any(type(cmd.get(k)) is not bool for k in ("lockTitle", "lockSummary")):
            raise InvalidPage("请选择下次是否保留你的文字。")
        state["page"].update(
            title=string(cmd.get("title"), 80),
            summary=string(cmd.get("summary"), 800, blank=True),
        )
        state["intro"] = {
            "lockTitle": cmd["lockTitle"],
            "lockSummary": cmd["lockSummary"],
        }
        return "标题和摘要已保存。"
    if action == "add":
        section = next(
            (s for s in state["page"]["sections"] if s["id"] == cmd.get("section")),
            None,
        )
        if not section or section["kind"] == "choice" or len(section["rows"]) >= 36:
            raise InvalidPage("这里不能再添加条目。")
        key = "my_" + uuid4().hex[:12]
        label = string(cmd.get("label", ""), 180, blank=True)
        text = string(cmd.get("text"), 6400)
        content = {"label": label, "text": text, "tag": ""}
        rows = [*section["rows"], {"id": key, **content, "refs": []}]
        validate(
            [
                {**s, "rows": rows} if s is section else s
                for s in state["page"]["sections"]
            ]
        )
        section["rows"] = rows
        state["edits"][key] = {**content, "base": content}
        return "加进了「" + section["title"] + "」。"
    section, row = _find(state, cmd.get("row"))
    key = row["id"]
    edit = state["edits"].get(key)
    current = _content(row, _picks(state))
    match action:
        case "choose" if section["kind"] == "choice":
            state["choices"][section["id"]] = key
            selected = edit or row
            return f"选了「{selected['label'] or selected['text'][:32]}」。"
        case "toggle" if section["kind"] == "checklist":
            if key in state["done"]:
                state["done"].remove(key)
                return "放回待办。"
            state["done"].append(key)
            return "又办妥了一件。"
        case "edit":
            mine = edit or {**current, "base": current}
            label = string(cmd.get("label", mine["label"]), 180, blank=True)
            text = string(cmd.get("text"), 6400, blank=True)
            if not (label or text):
                raise InvalidPage("请留下一项内容。")
            tag = string(cmd.get("tag", mine.get("tag", "")), 120, blank=True)
            state["edits"][key] = {**mine, "label": label, "text": text, "tag": tag}
            return "保存了你的修改，后续有不同意见会先问你。"
        case "unlock" | "accept" | "keep" if edit:
            if action != "unlock" and not _suggestion(current, edit):
                raise InvalidPage("目前没有等待确认的建议。")
            if action == "keep":
                edit["base"] = current
                return "保留你的写法。"
            del state["edits"][key]
            return (
                "已采用 DQX 的版本。" if action == "accept" else "已交还给 DQX 更新。"
            )
        case "remove" if section["kind"] != "choice":
            if len(section["rows"]) == 1:
                if len(state["page"]["sections"]) == 1:
                    raise InvalidPage("这是最后一项，可以改写它或归档整件事。")
                state["page"]["sections"].remove(section)
            else:
                section["rows"].remove(row)
            state["edits"].pop(key, None)
            if key in state["done"]:
                state["done"].remove(key)
            state["removed"].append(key)
            return "已移除，可以在历史版本中找回。"
        case _:
            raise InvalidPage("这一项不能这样操作。")


def _body(row: Data, *, price_only: bool = False) -> str:
    parts = []
    if row.get("selected"):
        parts.append("已选")
    if row.get("done"):
        parts.append("已完成")
    if row.get("locked"):
        parts.append("我改的")
    if row.get("label"):
        parts.append(f"「{row['label']}」")
    if "amount" in row:
        # 0 is meaningful. A model rewriting 7300 as 7300.0 is not a price change.
        amount = Decimal(str(row["amount"] or 0)).normalize()
        parts.append(f"{amount:f} {row['unit']}")
    elif price_only:
        parts.append("未列金额")
    if not price_only:
        if row.get("tag"):
            parts.append(f"〔{row['tag']}〕")
        if row.get("text"):
            parts.append(row["text"])
    return " · ".join(parts)


def _change(key: str, title: str, old: str, new: str, kind: str = "changed") -> Data:
    return {"id": key, "title": title, "before": old, "after": new, "kind": kind}


def _reordered(before: list[str], after: list[str]) -> dict[str, tuple[int, int]]:
    # Compare relative order so inserting a paragraph does not mark every
    # paragraph below it as changed.
    common = set(before) & set(after)
    left = [k for k in before if k in common]
    right = [k for k in after if k in common]
    return {
        k: (before.index(k) + 1, after.index(k) + 1)
        for i, k in enumerate(right)
        if left[i] != k and before.index(k) != after.index(k)
    }


def _group_name(key: str, groups: dict[str, Data]) -> str:
    return f"第 {list(groups).index(key) + 1} 组「{groups[key]['title']}」"


def _connection(row: Data, groups: dict[str, Data]) -> str:
    if group := row.get("dependsOn"):
        return f"随{_group_name(group, groups)}变化"
    return "独立内容"


def _quotes(row: Data) -> set[tuple[str, str]]:
    return {(r["source"], r["quote"]) for r in row.get("refs", [])}


def _evidence(quotes: set[tuple[str, str]]) -> str:
    return "、".join(f"「{quote}」" for _, quote in sorted(quotes)) or "无引用"


def diff(before: Data, after: Data) -> list[Data]:
    """Describe visible changes with stable row IDs and reserved metadata IDs."""
    if not before["sections"]:
        return []
    changes = []
    for field, title in (("title", "标题"), ("summary", "摘要")):
        a, b = before.get(field, ""), after.get(field, "")
        if a != b:
            changes.append(_change("@" + field, title, a, b))

    for field, title in (("title", "标题"), ("summary", "摘要")):
        key = "suggested" + field.title()
        suggestion = after.get("intro", {}).get(key)
        if suggestion and before.get("intro", {}).get(key) != suggestion:
            changes.append(
                _change("@" + key, title, before.get(field, ""), suggestion, "conflict")
            )

    old_groups: dict[str, Data] = {s["id"]: s for s in before.get("sections", [])}
    new_groups: dict[str, Data] = {s["id"]: s for s in after.get("sections", [])}
    matches = _match_sections(old_groups, new_groups)
    # An unmatched new group may reuse a former ID now owned by a renamed
    # sibling. Give it a distinct place in the order without pairing it twice.
    order = [matches.get(k, "@" + k) for k in new_groups]
    moved = _reordered(list(old_groups), order)
    positions: dict[str, tuple[int, int]] = {}
    for key, part in new_groups.items():
        if key not in matches:
            continue
        previous = old_groups[matches[key]]
        positions.update(_reordered(_ids(previous), _ids(part)))
        a, b = previous["title"], part["title"]
        if previous["kind"] != part["kind"]:
            kinds = {
                "choice": "选项",
                "checklist": "待办",
                "draft": "草稿",
                "timeline": "时间线",
                "note": "笔记",
                "table": "对照表",
            }
            a += " · " + kinds[previous["kind"]]
            b += " · " + kinds[part["kind"]]
        if matches[key] in moved:
            i, j = moved[matches[key]]
            a, b = f"第 {i} 组 · {a}", f"第 {j} 组 · {b}"
        if a != b:
            changes.append(_change("@section:" + key, part["title"], a, b))

    left, right = index(before), index(after)
    for key in dict.fromkeys([*right, *left]):
        part, row = right.get(key, ({}, {}))
        previous, old = left.get(key, ({}, {}))
        title = (part or previous)["title"]
        if not old or not row:
            changes.append(
                _change(
                    key, title, _body(old), _body(row), "added" if row else "removed"
                )
            )
            continue
        price_only = (
            bool(row.get("label"))
            and any(old.get(k) != row.get(k) for k in ("amount", "unit"))
            and all(old.get(k) == row.get(k) for k in ("label", "tag", "text"))
        )
        a, b = _body(old, price_only=price_only), _body(row, price_only=price_only)
        if row.get("suggestion") and row["suggestion"] != old.get("suggestion"):
            changes.append(_change(key, title, a, row["suggestion"], "conflict"))
            continue
        if old.get("suggestion") and not row.get("suggestion") and row.get("locked"):
            a += " · 待确认建议：" + old["suggestion"]
        if key in positions:
            i, j = positions[key]
            a, b = f"第 {i} 条 · {a}", f"第 {j} 条 · {b}"
        if matches.get(part["id"]) != previous["id"]:
            a = f"{_group_name(previous['id'], old_groups)} · {a}"
            b = f"{_group_name(part['id'], new_groups)} · {b}"
        link = row.get("dependsOn")
        if (matches.get(link) if link else "") != old.get("dependsOn", ""):
            a += " · " + _connection(old, old_groups)
            b += " · " + _connection(row, new_groups)
        earlier, current = _quotes(old), _quotes(row)
        if earlier != current and not (old.get("locked") or row.get("locked")):
            a += " · 原出处 " + _evidence(earlier)
            b += " · 现出处 " + _evidence(current)
        if a != b:
            changes.append(_change(key, title, a, b))
    return changes


def consequences(before: Data, after: Data, row: object) -> list[Data]:
    """What the owner's own move changed elsewhere. The move itself is no news."""
    earlier, current = index(before), index(after)
    for key in earlier.keys() & current.keys():
        for mark in ("selected", "done", "locked"):
            earlier[key][1][mark] = current[key][1][mark]
    added = current.keys() - earlier.keys()
    return [
        c
        for c in diff(before, after)
        if c["id"] != row and c["id"] not in added and not c["id"].startswith("@")
    ]


def headline(before: Data, after: Data, fallback: str) -> str:
    """State only prices actually visible in this revision, at the selected quantity."""
    shown = index(before)
    if not shown:
        return fallback
    changed = []
    for group in after["sections"]:
        if group["kind"] != "choice":
            continue
        chosen = next(r for r in group["rows"] if r["selected"])
        previous = next(
            (
                shown[r["id"]][1]
                for r in group["rows"]
                if r["id"] in shown and shown[r["id"]][1].get("selected")
            ),
            None,
        )
        if not previous or "amount" not in previous or "amount" not in chosen:
            continue
        if chosen.get("unit") != previous.get("unit") or (
            chosen["amount"] == previous["amount"]
            and chosen["label"] == previous["label"]
        ):
            continue
        old = format(Decimal(str(previous["amount"])).normalize(), "f")
        new = format(Decimal(str(chosen["amount"])).normalize(), "f")
        unit = chosen["unit"]
        before_label = (
            (previous["label"] + " ") if previous["label"] != chosen["label"] else ""
        )
        after_label = (chosen["label"] + " ") if before_label else ""
        name = group["title"] if before_label else chosen["label"]
        changed.append(
            f"{name} · {before_label}{old} {unit} → {after_label}{new} {unit}"
        )
    if changed:
        return "，".join(changed[:3])[:260]
    return fallback
