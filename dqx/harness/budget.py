"""Local request admission. Measure compact JSON bytes, not billable tokens."""

import json
from typing import Any

from dqx.runtime.types import Block, Message

from .fold import shortened

TEXT_LIMIT = 256 * 1024
IMAGE_LIMIT = 8 * 1024 * 1024
LIMIT_HINT = "这次输入太长，请缩小资料范围或分开处理。"


def size(value: object) -> int:
    """Compact JSON bytes, as a request is measured against the local limit."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def fit(
    system: str,
    messages: list[Message],
    tools: list[dict[str, Any]] | None,
    limit: int = TEXT_LIMIT,
) -> tuple[list[Message], dict[str, int]]:
    """Reclaim older successful read observations first. Keep the final batch intact."""
    total = size({"system": system, "messages": messages, "tools": tools})
    system_bytes, tool_bytes = size(system), size(tools)
    candidates: list[tuple[int, int, Block]] = []
    result_bytes = images = last = clipped = 0
    for i, msg in enumerate(messages):
        for j, block in enumerate(msg["content"]):
            if block["type"] != "tool_result":
                continue
            last = i
            body = block["content"]
            if (
                isinstance(body, list)
                and body
                and all(isinstance(b, dict) and b.get("type") == "image" for b in body)
            ):
                images += size(body)
            elif isinstance(body, str):
                result_bytes += size(body)
                if " [Earlier output truncated" in body:
                    clipped += 1
                if not block.get("is_error") and len(body) > 256:
                    candidates.append((i, j, block))
            else:
                result_bytes += size(body)
    original = total - images
    remaining = original
    fitted = list(messages)
    removed = repeated = 0
    # An identical body still available later is cheaper to sacrifice than
    # unique evidence. Never replace an action receipt, even if duplicated.
    duplicates: set[tuple[int, int]] = set()
    if remaining > limit:
        seen: set[str] = set()
        for i, j, block in reversed(candidates):
            if block["content"] in seen:
                duplicates.add((i, j))
            seen.add(block["content"])
        candidates.sort(key=lambda c: (c[0], c[1]) not in duplicates)
    for i, j, block in candidates:
        if remaining <= limit:
            break
        if i == last:
            continue
        body = block["content"]
        # Never mask an action receipt or a pending approval. The nearest
        # assistant message owns these ids, which can recur in later turns.
        prior = messages[i - 1] if i else None
        if not prior or not any(
            b["type"] == "tool_use"
            and b["id"] == block["tool_use_id"]
            and b["name"] in {"read_file", "browser_open", "browser_read"}
            for b in prior["content"]
        ):
            continue
        marker = shortened(body, 0)
        if fitted[i] is messages[i]:
            fitted[i] = messages[i] | {"content": list(messages[i]["content"])}
        fitted[i]["content"][j] = block | {"content": marker}
        remaining -= size(body) - size(marker)
        removed += 1
        repeated += int((i, j) in duplicates)
    return fitted, {
        "system_bytes": system_bytes,
        "tools_bytes": tool_bytes,
        "history_bytes": original - system_bytes - tool_bytes - result_bytes,
        "observation_bytes": result_bytes,
        "image_bytes": images,
        "clipped_results": clipped,
        "masked_results": removed,
        "duplicates_masked": repeated,
        "text_bytes": remaining,
        "limit_bytes": limit,
    }
