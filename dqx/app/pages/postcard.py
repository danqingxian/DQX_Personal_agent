"""Make a recipient's copy from an explicit allowlist, never by erasing secrets."""

import hashlib
import re
from copy import deepcopy

from dqx.app import items

from . import page
from .compose import Data, InvalidPage, string

_REPLY = re.compile(r"(?<![a-zA-Z0-9])dqx-([a-f0-9]{24})(?![a-zA-Z0-9])")


def _code(item: Data, row: str) -> str:
    # This identifies a proposal for one option of one edition. It authenticates
    # neither the sender nor an action. Only the owner's regular choose can write.
    message = f"dqx-pick-1:{item['id']}:{item['state']['edition']}:{row}"
    return hashlib.sha256(message.encode()).hexdigest()[:24]


def _try(state: Data, row: str) -> Data:
    if not row:
        return page.view(state)
    copy = deepcopy(state)
    page.operate(copy, {"action": "choose", "row": row})
    return page.view(copy)


def _make(item: Data, cmd: Data) -> Data:
    title = string(cmd.get("title"), 60)
    group = string(cmd.get("group"), 48, blank=True)
    keys = cmd.get("rows")
    state = item["state"]
    doc = page.view(state)
    visible = page.index(doc)
    if (
        not isinstance(keys, list)
        or len(keys) > 96
        or any(
            not isinstance(k, str)
            or k not in visible
            or visible[k][0]["kind"] == "choice"
            for k in keys
        )
        or len(set(keys)) != len(keys)
    ):
        raise InvalidPage("请重新勾选要给对方看的内容。")
    if not group and not keys:
        raise InvalidPage("请至少选一行。")
    if any(type(cmd.get(k)) is not bool for k in ("showAmount", "showText", "showTag")):
        raise InvalidPage("请确认要附上哪些信息。")
    rows = [
        r
        for s in doc["sections"]
        if s["id"] == group and s["kind"] == "choice"
        for r in s["rows"]
    ]
    if group and not rows:
        raise InvalidPage("请选这一版里的一组方案。")
    options = []
    for idx, row in enumerate(rows or [None]):
        variant = page.index(_try(state, row["id"] if row else ""))
        label = row["label"] if row else ""
        if row and not label:
            raise InvalidPage("有个选项没有名字。请先给它加一个标题。")
        reply = (
            f"我选 {chr(65 + idx)} · {label} 〔dqx-{_code(item, row['id'])}〕"
            if row
            else ""
        )
        opt = {
            "label": label,
            "text": row["text"] if row and cmd["showText"] else "",
            "tag": row["tag"] if row and cmd["showTag"] else "",
            "reply": reply,
            "lines": [
                {"label": r["label"], "text": r["text"]}
                for k, (_, r) in variant.items()
                if k in keys
            ],
        }
        if row and cmd["showAmount"] and "amount" in row:
            opt.update(amount=row["amount"], unit=row["unit"])
        options.append(opt)
    return {"title": title, "options": options}


def _pick(item: Data, cmd: Data) -> Data:
    text = string(cmd.get("text"), 2000)
    codes = _REPLY.findall(text)
    if len(codes) != 1:
        raise InvalidPage("请粘贴一个完整的选择，包含末尾的 dqx- 编号。")
    state = item["state"]
    original = page.view(state)
    for key, (part, row) in page.index(original).items():
        if part["kind"] == "choice" and codes[0] == _code(item, key):
            return {
                "row": key,
                "label": row["label"],
                "selected": row["selected"],
                "changes": page.diff(original, _try(state, key)),
            }
    raise InvalidPage("这份选择来自别的页面或旧的一版。请核对现在的方案，再手动选。")


def preview(item: Data, cmd: Data, kind: str) -> Data:
    if type(cmd.get("revision")) is not int or cmd["revision"] != item["revision"]:
        raise items.Conflict
    if not item["state"].get("page") or item["state"]["archived"]:
        raise InvalidPage("请先打开一份正在使用的成果。")
    if kind == "postcard":
        return _make(item, cmd)
    if kind == "pick":
        return _pick(item, cmd)
    raise InvalidPage("无法识别这个操作。")
