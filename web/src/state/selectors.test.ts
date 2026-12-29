import { describe, expect, it } from "vitest";
import type { Event, Turn } from "../api/types";
import { empty, reduce, type Action, type State } from "./reducer";
import { activity, chatRows, taskTitle } from "./selectors";
import { BLANK } from "./testing";

let id = 0;
function ev(type: string, data: Record<string, unknown>, turn = "t1", thread = "main"): Action {
  const event: Event = { id: ++id, session: "main", thread, turn, type, at: id, data };
  return { type: "event", event };
}
const text = (t: string) => [{ type: "text", text: t }];
const fold = (actions: Action[]): State => actions.reduce(reduce, empty);

describe("chatRows", () => {
  it("keeps a steer on screen from acceptance until the Turn reads it", () => {
    id = 0;
    const accepted = fold([
      ev("turn.queued", { request_id: "a" }),
      ev("message.committed", { role: "user", content: text("帮我订票"), origin: "owner" }),
      ev("turn.started", { run: 1 }),
      { type: "send", request_id: "b", thread: "main", text: "改成下午", at: 1 },
      ev("signal.received", { kind: "steer", request_id: "b", payload: { thread: "main", text: "改成下午" } }),
    ]);
    const rows = (s: State) => chatRows(s, "main").map((r) => [r.kind, "text" in r ? r.text : "", r.kind === "user" ? (r.delivery ?? "") : ""]);
    expect(rows(accepted)).toEqual([
      ["user", "帮我订票", ""],
      ["thinking", "", ""],
      ["user", "改成下午", "steer"],
    ]);
    const read = [
      ev("signal.consumed", { kind: "steer", request_id: "b" }),
      ev("message.committed", { role: "user", content: text("改成下午"), origin: "owner" }),
    ].reduce(reduce, accepted);
    expect(rows(read)).toEqual([
      ["user", "帮我订票", ""],
      ["user", "改成下午", ""],
      ["thinking", "", ""],
    ]);
  });

  it("forgets a steer whose Turn ended before reading it", () => {
    id = 0;
    const s = fold([
      ev("turn.queued", { request_id: "a" }),
      ev("turn.started", { run: 1 }),
      ev("signal.received", { kind: "steer", request_id: "b", payload: { text: "改成下午" } }),
      ev("turn.cancelled", {}),
    ]);
    expect(s.steers).toEqual({});
  });

  it("does not draw what a timer or watch said as the owner's words", () => {
    id = 0;
    const s = fold([
      ev("turn.queued", { request_id: "timer:1:5" }),
      ev("message.committed", { role: "user", content: text("Timer due: 交房租"), origin: "timer" }),
      ev("message.committed", { role: "assistant", content: text("该交房租了。"), origin: null }),
      ev("turn.succeeded", {}),
    ]);
    expect(chatRows(s, "main").map((r) => r.kind)).toEqual(["woken", "assistant", "foot"]);
  });

  it("shows a failed Turn's reason right after its messages, not at the end", () => {
    id = 0;
    const s = fold([
      ev("turn.queued", { request_id: "a" }),
      ev("message.committed", { role: "user", content: text("第一句") }),
      ev("turn.started", { run: 1 }),
      ev("turn.failed", { error: { code: "model_request", message: "模型拒绝了请求" } }),
      ev("turn.queued", { request_id: "b" }, "t2"),
      ev("message.committed", { role: "user", content: text("第二句") }, "t2"),
    ]);
    expect(chatRows(s, "main").map((r) => [r.kind, r.kind === "failed" ? r.reason : "text" in r ? r.text : ""])).toEqual([
      ["user", "第一句"],
      ["failed", "模型拒绝了请求"],
      ["foot", ""],
      ["user", "第二句"],
      ["thinking", ""],
    ]);
  });

  it("knows a failed Turn without its reason, as an old snapshot gives it", () => {
    const turn: Turn = { id: "t9", session: "main", thread: "main", request_id: "x", status: "FAILED", wait: null, runs: 1, error: null, created_at: 1, updated_at: 2 };
    const s = reduce(empty, { type: "snapshot", snapshot: { ...BLANK, cursor: 5, turns: [turn] } });
    expect(chatRows(s, "main")).toEqual([{ kind: "failed", key: "ft9", turn: "t9", reason: null }]);
  });

  it("streams the preview, and shows thinking while the preview has a gap", () => {
    id = 0;
    const base = fold([ev("turn.queued", { request_id: "a" }), ev("turn.started", { run: 1 })]);
    const typing = reduce(base, { type: "delta", delta: { turn: "t1", run: 1, seq: 0, text: "正在" } });
    expect(chatRows(typing, "main").at(-1)).toMatchObject({ kind: "assistant", text: "正在", streaming: true });
    const gap = reduce(base, { type: "delta", delta: { turn: "t1", run: 1, seq: 3, text: "一半" } });
    expect(chatRows(gap, "main").at(-1)).toMatchObject({ kind: "thinking" });
  });

  it("lists unconfirmed messages last and leaves other threads out", () => {
    id = 0;
    const s = fold([
      ev("message.committed", { role: "user", content: text("群里的话") }, "g1", "group"),
      { type: "send", request_id: "r1", thread: "main", text: "在吗", at: 1 },
      { type: "send_failed", request_id: "r1" },
    ]);
    expect(chatRows(s, "main")).toEqual([{ kind: "user", key: "or1", text: "在吗", delivery: "failed", request_id: "r1" }]);
    expect(activity(s, "main")).toBe("idle");
  });
});

describe("a helper's chat", () => {
  const done = (turn: string, thread: string, callId: string, name: string, input: Record<string, unknown>, result: string): Action[] => [
    ev("message.committed", { role: "assistant", content: [{ type: "tool_use", id: callId, name, input }] }, turn, thread),
    ev("message.committed", { role: "user", content: [{ type: "tool_result", tool_use_id: callId, content: result, is_error: false }] }, turn, thread),
  ];

  it("weaves in its other threads in the order things happened", () => {
    id = 0;
    const s = fold([
      ev("message.committed", { role: "user", content: text("周二有空吗"), origin: "owner" }, "a", "dm-calendar"),
      ev("message.committed", { role: "user", content: text("Delegated task. Only the owner can grant permissions.\n查周五下午的空档"), origin: "delegate" }, "b", "child-x"),
      ev("message.committed", { role: "assistant", content: text("周五 3 点后有空") }, "b", "child-x"),
      ev("message.committed", { role: "assistant", content: text("周二下午有空") }, "a", "dm-calendar"),
    ]);
    expect(chatRows(s, "dm-calendar").flatMap((r) => ("text" in r ? [r.text] : []))).toEqual(["周二有空吗", "周二下午有空"]);
    const merged = chatRows(s, "dm-calendar", ["child-x"]).filter((r) => "text" in r);
    expect(merged.map((r) => ("text" in r ? r.text : ""))).toEqual(["周二有空吗", "Delegated task. Only the owner can grant permissions.\n查周五下午的空档", "周五 3 点后有空", "周二下午有空"]);
  });

  it("names a handed-over task by what it was asked, without the prefix", () => {
    id = 0;
    const s = fold([ev("message.committed", { role: "user", content: text("Delegated task. Only the owner can grant permissions.\n查周五下午的空档"), origin: "delegate" }, "b", "child-x")]);
    expect(taskTitle(s, "child-x")).toBe("查周五下午的空档");
    expect(taskTitle(s, "nowhere")).toBe("另一件事");
  });

  it("turns a timer it set up into one line, and keeps other tools as tool rows", () => {
    id = 0;
    const s = fold([
      ...done("a", "main", "c1", "follow_up", { note: "餐厅回信就告诉你", in: 3600 }, "ok"),
      ...done("a", "main", "c2", "fetch_url", { url: "https://example.com" }, "page"),
    ]);
    const rows = chatRows(s, "main");
    expect(rows.filter((r) => r.kind === "system").map((r) => ("text" in r ? r.text : ""))).toEqual(["新建了提醒「餐厅回信就告诉你」"]);
    const tools = rows.find((r) => r.kind === "tools");
    expect(tools && tools.kind === "tools" ? tools.calls.map((c) => c.name) : []).toEqual(["fetch_url"]);
  });
});

it("folds consecutive desktop steps without crossing an owner message or another tool", () => {
  const call = (key: string, name = "cloud_desktop") => ev("message.committed", {
    role: "assistant", content: [{ type: "tool_use", id: key, name, input: { action: "look" } }],
  });
  const rows = chatRows(fold([
    call("a"), call("b"), call("c", "fetch_url"), call("d"),
    ev("message.committed", { role: "user", origin: "owner", content: text("继续") }), call("e"),
  ]), "main");
  expect(rows.filter((row) => row.kind !== "foot").map((row) => row.kind === "tools" ? row.calls.length : row.kind)).toEqual([2, 1, 1, "user", 1]);
});
