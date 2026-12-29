"""A stateless subset of the Anthropic Messages API for the local stack."""

import asyncio
import json
import socket
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

# No top-level domain: fixtures and recordings must not look like real addresses.
HR = "hr@xinghe"
INVITE = {
    "id": "invite",
    "thread": "interview",
    "from": HR,
    "date": "2026-01-05T09:00:00+08:00",
    "subject": "Interview invitation from Xinghe",
    "body": "We'd like to meet you on Friday at 10 AM Singapore time. Can you join us?",
}

LONG = """# Preparing for the Xinghe interview

The team has suggested **Friday at 10 AM Singapore time**. Keep the invitation
open while you check your calendar. Leave fifteen minutes before the call to
test the link and put your notes in order.

## Pick two examples

1. A project where you had to make a decision with incomplete information.
2. A production incident where your first explanation turned out to be wrong.

For each story, start with what the user noticed. Explain how you reproduced
the issue, which other explanations you tested, and what convinced you to
make a change. End with the measurement you used to check the outcome.

## A short exercise

Suppose the interviewer gives you a stream of updates and asks how to resume
after a disconnect. Start with the smallest example you can run.

```python
def resume(events, cursor):
    for event in events:
        if event["id"] > cursor:
            yield event
            cursor = event["id"]
```

Try an empty stream, two consecutive updates and a duplicate. Then discuss
what happens if the connection drops before the consumer saves its cursor.

## Questions for the team

- What would a successful first month look like?
- How does the team decide which reliability work to prioritize?
- Can you describe a recent change that came from customer feedback?

## After the call

Write down the next step and who owns it while you still remember the details.
If the team promised a date, put a reminder on your calendar for the following
working day. Keep any follow-up short and refer to a specific part of the conversation.
"""
SLOW = "".join(
    f"Step {i:02d} of 20. The stream is still open. You can steer, cancel, or reconnect while this reply arrives.\n"
    for i in range(1, 21)
)


@dataclass(frozen=True)
class Text:
    value: str
    width: int = 4


@dataclass(frozen=True)
class Tool:
    name: str
    arguments: dict[str, Any]


READ = (
    Tool("mail_search", {"query": HR}),
    Tool("mail_read", {"id": INVITE["id"]}),
)
SEND = Tool(
    "mail_send",
    {
        "to": HR,
        "subject": "Re: " + INVITE["subject"],
        "body": "Thank you for the invitation. Friday at 10 AM Singapore time works for me.",
    },
)
ZHOU = "zhou@lab"
# Called together in one reply; the step is over when every bot has answered.
HANDOUT = tuple(
    Tool("delegate", {"to": bot, "task": task, "wait": True})
    for bot, task in {
        "calendar": "查周五下午哪段空着。",
        "research": "找周老师最近发的论文，附上出处。",
        "mail": "写一封约周五下午见面的邮件草稿。",
    }.items()
)
LETTER = Tool(
    "mail_send",
    {
        "to": ZHOU,
        "subject": "约周五下午聊聊合作",
        "body": "周老师好，\n想约您周五下午 3 点聊聊合作的事，大概一小时。您看方便吗？",
    },
)


def _by(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


OPEN = Tool(
    "item_open", {"title": "半年内换到后端工作", "state": {"stage": "准备材料"}}
)
PLAN = Tool(
    "plan_set",
    {
        "goal": "拿到一份满意的后端 offer 并签下来",
        "review_days": 7,
        "steps": [
            {"title": "改好简历", "done_when": "主人确认简历定稿", "due": _by(7)},
            {
                "title": "投出 30 家",
                "done_when": "投递记录满 30 家，或主人说投满了",
                "due": _by(45),
            },
            {
                "title": "完成 5 场面试",
                "done_when": "日历里有 5 场已结束的面试，或主人说面完了",
                "due": _by(120),
            },
        ],
    },
)
type Step = Tool | tuple[Tool, ...] | Text | None
SCENARIOS: dict[str, tuple[Step, ...]] = {
    "长": (Text(LONG, 12),),
    "工具": (
        *READ,
        Text("Xinghe invited you to an interview on Friday at 10 AM Singapore time."),
    ),
    "审批": (*READ, SEND, Text(f"Sent your interview confirmation to {HR}.")),
    "失败": (None,),
    "慢": (Text(SLOW),),
    "哪段空着": (Text("周五下午 3 点到 5 点空着。"),),
    "发的论文": (Text("上个月发了一篇，讲怎么共享数据。"),),
    "邮件草稿": (Text("约时间的邮件写好了，定在下午 3 点。"),),
    "求职计划": (OPEN, Text("建好了，计划在事项里。以后每周我自己查一次进度。")),
    "定稿": (
        Tool("step_done", {"step": 1}),
        Text("核对过了，第一步完成。下一步是投简历。"),
    ),
    "帮我准备": (HANDOUT, LETTER, Text("发出去了。等周老师回信。")),
}


def decide(messages: list[dict[str, Any]]) -> Step:
    """Resume the first matching script using only results since the last owner text."""
    owner = ""
    calls: dict[str, str] = {}
    results: dict[str, dict[str, Any]] = {}
    for message in messages:
        for block in message["content"]:
            match message["role"], block["type"]:
                case "user", "text":
                    # DQX prepends clock and recall blocks before the owner's text.
                    owner = block["text"]
                    calls.clear()
                    results.clear()
                case "assistant", "tool_use":
                    calls[block["id"]] = block["name"]
                case "user", "tool_result":
                    if name := calls.get(block["tool_use_id"]):
                        results[name] = block

    if owner.startswith(
        ("你是 DQX，给一个人设计", "你正在本机 DQX", "你为一次多人共同费用")
    ):
        return _page(owner)
    if (verdict := _check(owner)) is not None:
        return verdict
    scenarios = SCENARIOS
    if owner.startswith("Continue the current item."):
        # The item's own first Turn quotes the request that opened it.
        done = Text("计划排好了：先改简历，再投 30 家，再面 5 场。简历定稿了告诉我。")
        scenarios = {"Continue": (PLAN, done)}
    for keyword, steps in scenarios.items():
        if keyword not in owner:
            continue
        for step in steps:
            if isinstance(step, tuple):
                if step[0].name not in results:
                    return step
                continue
            if not isinstance(step, Tool) or step.name not in results:
                return step
            result = results[step.name]
            if result.get("is_error"):
                if step.name == "mail_send" and result["content"] == "Approval denied":
                    return Text("You denied the request. No email was sent.")
                return Text(f"{step.name} did not complete: {result['content']}.")
            if step.name == "mail_send" and result["content"] == "Confirmed by owner":
                return Text(
                    "You confirmed the email was sent. I did not send it again."
                )
    return Text(f"Received: {owner[:20]}")


def _check(prompt: str) -> Text | None:
    """Stand in for the separate check of a plan's step: the owner's last word is the evidence."""
    try:
        evidence = json.loads(prompt)["evidence"]
    except (ValueError, KeyError, TypeError):
        return None
    said = [e for e in evidence if e["from"] == "owner"][-1:]
    verdict: dict[str, Any] = {"met": False, "missing": "主人还没说做完了"}
    if said and any(
        word in said[0]["text"] for word in ("定稿", "投满", "面完", "签了")
    ):
        verdict = {"met": True, "n": said[0]["n"], "quote": said[0]["text"][:80]}
    return Text(json.dumps(verdict, ensure_ascii=False), 256)


def _page(prompt: str) -> Text:
    try:
        task = json.loads(prompt.splitlines()[-1])
    except ValueError:
        return Text("请提供页面资料。")
    if "这次任务" in task:
        return Text(
            json.dumps(
                {"answer": "已核对本次问题。请确认下一步安排。"}, ensure_ascii=False
            ),
            256,
        )
    if "表头" in task:
        return Text('{"clarify":"请确认由谁统一收退。"}', 256)
    goal = task["主人目标"]
    rows = []
    for source in task["本次材料"]:
        text = source["text"][:240]
        rows.append(
            {
                "id": source["id"],
                "label": source["name"][:120],
                "text": text,
                "refs": [{"source": source["id"], "quote": text[:60]}],
            }
        )
    answer = {
        "title": goal[:60],
        "summary": (task["主人后续交代"] or [goal])[-1][:400],
        "sections": [
            {
                "id": "materials",
                "kind": "note",
                "title": "整理结果",
                "rows": rows or [{"id": "goal", "text": goal}],
            },
            {
                "id": "todo",
                "kind": "checklist",
                "title": "下一步",
                "rows": [{"id": "review", "text": "核对资料和安排"}],
            },
        ],
    }
    return Text(json.dumps(answer, ensure_ascii=False), 512)


def _sse(kind: str, **fields: object) -> str:
    data = json.dumps({"type": kind, **fields}, ensure_ascii=False)
    return f"event: {kind}\ndata: {data}\n\n"


async def _stream(
    step: Tool | tuple[Tool, ...] | Text, count: int
) -> AsyncIterator[str]:
    usage = {"input_tokens": 128 + 32 * count, "cache_read_input_tokens": 512}
    yield _sse("message_start", message={"usage": usage})
    index = 0
    if not isinstance(step, Text):
        value = ""
        calls = step if isinstance(step, tuple) else (step,)
        for index, call in enumerate(calls):
            suffix = f"_{index}" if index else ""
            content = {
                "type": "tool_use",
                "name": call.name,
                "id": f"call_{count}{suffix}",
                "input": {},
            }
            arguments = json.dumps(call.arguments)
            value += arguments
            yield _sse("content_block_start", index=index, content_block=content)
            yield _sse(
                "content_block_delta",
                index=index,
                delta={"type": "input_json_delta", "partial_json": arguments},
            )
            if index < len(calls) - 1:
                yield _sse("content_block_stop", index=index)
        reason = "tool_use"
    else:
        value = step.value
        yield _sse(
            "content_block_start", index=0, content_block={"type": "text", "text": ""}
        )
        for i in range(0, len(value), step.width):
            yield _sse(
                "content_block_delta",
                index=0,
                delta={"type": "text_delta", "text": value[i : i + step.width]},
            )
            await asyncio.sleep(0.04)
        reason = "end_turn"
    yield _sse("content_block_stop", index=index)
    yield _sse(
        "message_delta",
        delta={"stop_reason": reason},
        usage={"output_tokens": (len(value) + 3) // 4},
    )
    yield _sse("message_stop")


async def _messages(request: Request) -> Response:
    messages = (await request.json())["messages"]
    step = decide(messages)
    if step is None:
        return JSONResponse(
            {
                "error": {
                    "type": "invalid_request_error",
                    "message": "Simulated rejection",
                }
            },
            status_code=400,
        )
    return StreamingResponse(
        _stream(step, len(messages)), media_type="text/event-stream"
    )


if __name__ == "__main__":
    app = Starlette(routes=[Route("/v1/messages", _messages, methods=["POST"])])
    config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1)
    given = sys.argv[1].removeprefix("port=")
    with (
        socket.create_server(("127.0.0.1", int(given)))
        if given != sys.argv[1]
        else socket.socket(fileno=int(given))
    ) as listener:
        asyncio.run(uvicorn.Server(config).serve([listener]))
