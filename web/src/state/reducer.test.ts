import { describe, expect, it } from "vitest";
import type { Delta, Event, Snapshot } from "../api/types";
import { empty, reduce, type Action, type State } from "./reducer";
import { chatRows } from "./selectors";

let nextId = 0;
function ev(type: string, data: Record<string, unknown> = {}, turn: string | null = "t1"): Action {
  const event: Event = { id: ++nextId, session: "main", thread: "main", turn, type, at: 100 + nextId, data };
  return { type: "event", event };
}

function fold(actions: Action[], from: State = empty): State {
  return actions.reduce(reduce, from);
}

const d = (seq: number, text: string, run = 1, turn = "t1"): Action => ({ type: "delta", delta: { turn, run, seq, text } });

describe("a plain answer", () => {
  it("turns the sent message into a Turn, previews the reply and keeps only the committed message", () => {
    nextId = 0;
    const s = fold([
      { type: "send", request_id: "r1", thread: "main", text: "你好", at: 1 },
      ev("turn.queued", { request_id: "r1" }),
      ev("message.committed", { role: "user", content: [{ type: "text", text: "你好" }] }),
      ev("turn.started", { run: 1 }),
      d(0, "你"),
      d(1, "好呀"),
    ]);
    expect(s.outgoing).toEqual([]);
    expect(s.turns.t1?.status).toBe("RUNNING");
    expect(s.previews.t1).toEqual({ run: 1, seq: 1, text: "你好呀", gap: false });

    const done = fold(
      [ev("message.committed", { role: "assistant", content: [{ type: "text", text: "你好呀" }] }), ev("turn.succeeded")],
      s,
    );
    expect(done.previews).toEqual({});
    expect(done.turns).toEqual({});
    expect(done.messages.map((m) => m.role)).toEqual(["user", "assistant"]);
    expect(done.cursor).toBe(nextId);
  });
});

describe("a restart in the middle of a reply", () => {
  it("drops the half sentence from the interrupted run", () => {
    nextId = 0;
    const s = fold([ev("turn.queued", { request_id: "r1" }), ev("turn.started", { run: 1 }), d(0, "半句"), ev("turn.started", { run: 2 })]);
    expect(s.previews).toEqual({});
    expect(s.turns.t1?.runs).toBe(2);
    expect(reduce(s, d(0, "整句", 2)).previews.t1).toEqual({ run: 2, seq: 0, text: "整句", gap: false });
  });
});

describe("dropped delta frames", () => {
  it("hide the preview instead of showing the middle of a sentence", () => {
    const s = fold([d(0, "第一段"), d(2, "第三段"), d(3, "第四段")]);
    expect(s.previews.t1).toEqual({ run: 1, seq: 2, text: "", gap: true });
  });

  it("hide a preview whose start was missed, such as after a reconnect", () => {
    expect(fold([d(4, "back, DQX!")]).previews.t1?.gap).toBe(true);
  });

  it("recover at the next model call", () => {
    nextId = 0;
    const s = fold([
      ev("turn.queued", { request_id: "r1" }),
      ev("turn.started", { run: 1 }),
      d(3, "缺了开头"),
      ev("message.committed", { role: "assistant", content: [{ type: "text", text: "完整的一段" }] }),
      d(0, "下一次"),
      d(1, "调用"),
    ]);
    expect(s.previews.t1).toEqual({ run: 1, seq: 1, text: "下一次调用", gap: false });
  });
});

describe("replays after a reconnect", () => {
  it("ignores events the state already contains", () => {
    nextId = 0;
    const first = ev("turn.queued", { request_id: "r1" });
    const s = fold([first, ev("turn.started", { run: 1 })]);
    expect(reduce(s, first)).toBe(s);
  });

  it("ignores unknown event types but moves the cursor", () => {
    nextId = 0;
    const s = fold([ev("something.new", { x: 1 })]);
    expect(s.cursor).toBe(1);
    expect(s.turns).toEqual({});
  });
});

describe("a tool that needs approval", () => {
  it("tracks the tool run and the card until the result is applied", () => {
    nextId = 0;
    const call = { execution_id: "x1", turn: "t1", call_id: "c1", name: "mail_send", arguments: { to: "hr@xinghe" }, replay: "never", state: "PENDING" };
    const waiting = fold([
      ev("turn.queued", { request_id: "r1" }),
      ev("turn.started", { run: 1 }),
      ev("tool.requested", call),
      ev("interaction.requested", { id: "i1", execution_id: "x1", state: "AWAITING_APPROVAL", kind: "approval", prompt: { name: "mail_send", arguments: call.arguments, policy: "always" }, deadline: 999 }),
      ev("turn.waiting", { kind: "approval", interaction: "i1", deadline: 999 }),
    ]);
    expect(waiting.toolRuns.x1?.state).toBe("AWAITING_APPROVAL");
    expect(waiting.interactions.i1?.prompt.policy).toBe("always");
    expect(waiting.turns.t1?.wait).toEqual({ kind: "approval", interaction: "i1", deadline: 999 });

    const applied = fold(
      [
        ev("interaction.resolved", { id: "i1", answer: { decision: "approve" }, request_id: "r2" }),
        ev("turn.started", { run: 2 }),
        ev("tool.started", { execution_id: "x1", state: "RUNNING" }),
        ev("tool.result", { execution_id: "x1", state: "SUCCEEDED", result: { content: "sent", is_error: false } }),
        ev("message.committed", { role: "user", content: [{ type: "tool_result", tool_use_id: "c1", content: "sent", is_error: false }] }),
      ],
      waiting,
    );
    expect(applied.interactions).toEqual({});
    expect(applied.turns.t1?.wait).toBeNull();
    expect(applied.toolRuns.x1).toMatchObject({ state: "SUCCEEDED", result: { content: "sent", is_error: false }, applied: nextId });

    expect(fold([ev("turn.succeeded")], applied).toolRuns).toEqual({});
  });

  it("still words a refused call as refused once the Turn is over and its runs are gone", () => {
    nextId = 0;
    const call = { execution_id: "x1", turn: "t1", call_id: "c1", name: "mail_send", arguments: { to: "hr@xinghe" }, replay: "never", state: "PENDING" };
    const done = fold([
      ev("turn.queued", { request_id: "r1" }),
      ev("turn.started", { run: 1 }),
      ev("message.committed", { role: "assistant", content: [{ type: "tool_use", id: "c1", name: "mail_send", input: call.arguments }] }),
      ev("tool.requested", call),
      ev("interaction.requested", { id: "i1", execution_id: "x1", state: "AWAITING_APPROVAL", kind: "approval", prompt: { name: "mail_send", arguments: call.arguments, policy: "always" }, deadline: 999 }),
      ev("interaction.resolved", { id: "i1", answer: { decision: "deny" }, request_id: "r2" }),
      ev("tool.result", { execution_id: "x1", state: "DENIED", result: { content: "Approval denied", is_error: true } }),
      ev("message.committed", { role: "user", content: [{ type: "tool_result", tool_use_id: "c1", content: "Approval denied", is_error: true }] }),
      ev("turn.succeeded"),
    ]);
    expect(done.toolRuns).toEqual({});
    const tools = chatRows(done, "main").flatMap((r) => (r.kind === "tools" ? r.calls : []));
    expect(tools.map((t) => [t.state, t.closed])).toEqual([["DENIED", "deny"]]);
  });

  it("words refused and expired calls as such after a reload, from the snapshot alone", () => {
    const use = (id: string) => ({ type: "tool_use" as const, id, name: "mail_send", input: {} });
    const result = (id: string, content: string) => ({ type: "tool_result" as const, tool_use_id: id, content, is_error: true });
    const s = reduce(empty, {
      type: "snapshot",
      snapshot: {
        cursor: 9,
        messages: [
          { id: 1, thread: "main", turn: "t1", role: "assistant", content: [use("a"), use("b"), use("c")], origin: null, at: 1 },
          { id: 2, thread: "main", turn: "t1", role: "user", content: [result("a", "Approval denied"), result("b", "Approval expired"), result("c", "boom")], origin: null, at: 2 },
        ],
        turns: [], interactions: [], tool_runs: [], items: [], notifications: [], timers: [], watches: [], bots: [], threads: [], group: null, timeline: [], compactions: [],
        refused: [{ turn: "t1", call_id: "a", how: "deny" }, { turn: "t1", call_id: "b", how: "expired" }],
      },
    });
    const tools = chatRows(s, "main").flatMap((r) => (r.kind === "tools" ? r.calls : []));
    expect(tools.map((t) => [t.state, t.closed])).toEqual([["DENIED", "deny"], ["DENIED", "expired"], ["FAILED", null]]);
  });
});

describe("a failed Turn", () => {
  it("keeps the Turn and records why", () => {
    nextId = 0;
    const s = fold([
      ev("turn.queued", { request_id: "r1" }),
      ev("turn.started", { run: 1 }),
      ev("turn.failed", { error: { code: "model_request", message: "bad request" } }),
    ]);
    expect(s.turns.t1?.status).toBe("FAILED");
    expect(s.turns.t1?.error?.code).toBe("model_request");
  });
});

describe("messages the server has not confirmed", () => {
  it("can be marked unsent and sent again", () => {
    const s = fold([
      { type: "send", request_id: "r1", thread: "main", text: "在吗", at: 1 },
      { type: "send_failed", request_id: "r1" },
    ]);
    expect(s.outgoing[0]?.failed).toBe(true);
    expect(reduce(s, { type: "resend", request_id: "r1" }).outgoing[0]?.failed).toBe(false);
  });

  it("disappear when they become a steer", () => {
    nextId = 0;
    const s = fold([
      { type: "send", request_id: "r5", thread: "main", text: "改短些", at: 1 },
      ev("signal.received", { kind: "steer", request_id: "r5", payload: { text: "改短些" } }),
    ]);
    expect(s.outgoing).toEqual([]);
  });
});

// A recording holds the snapshot before and after a scenario, every frame in
// between, and a snapshot each time the Turn waited for an answer. Folding the
// frames onto the first snapshot must reach every later one.
interface Frame {
  t_ms: number;
  kind: "event" | "delta";
  data: Event | Delta;
}

interface Recording {
  scenario: string;
  snapshot_start: Snapshot;
  frames: Frame[];
  checkpoints: Snapshot[];
  snapshot_end: Snapshot;
}

const recordings = Object.values(
  import.meta.glob<Recording>("../mock/fixtures/*.json", { eager: true, import: "default" }),
);

function foldUntil(recording: Recording, cursor: number): State {
  let state = reduce(empty, { type: "snapshot", snapshot: recording.snapshot_start });
  for (const frame of recording.frames) {
    if (frame.kind === "delta") {
      state = reduce(state, { type: "delta", delta: frame.data as Delta });
      continue;
    }
    const event = frame.data as Event;
    if (event.id > cursor) break;
    state = reduce(state, { type: "event", event });
  }
  return state;
}

describe.skipIf(recordings.length === 0)("recordings from the real backend", () => {
  const cases = recordings.map((r) => [r.scenario, r] as const);

  it.each(cases)("%s folds to its final snapshot", (_, recording) => {
    const folded = foldUntil(recording, Infinity);
    expect(serverPart(folded)).toEqual(serverPart(fromSnapshot(recording.snapshot_end)));
    // Every recording ends with its Turn finished: no half sentence may remain.
    expect(folded.previews).toEqual({});
  });

  it.each(cases.filter(([, r]) => r.checkpoints.length > 0))("%s matches the snapshot at every wait", (_, recording) => {
    for (const checkpoint of recording.checkpoints) {
      expect(serverPart(foldUntil(recording, checkpoint.cursor))).toEqual(serverPart(fromSnapshot(checkpoint)));
    }
  });

  it("covers waiting for approval and a result nobody knows", () => {
    const states = recordings.flatMap((r) => r.checkpoints.flatMap((c) => c.tool_runs.map((t) => t.state)));
    expect(states).toContain("AWAITING_APPROVAL");
    expect(states).toContain("UNKNOWN");
  });
});

function fromSnapshot(snapshot: Snapshot): State {
  return reduce(empty, { type: "snapshot", snapshot });
}

function serverPart(s: State) {
  return { cursor: s.cursor, messages: s.messages, turns: s.turns, interactions: s.interactions, toolRuns: s.toolRuns, threads: s.threads };
}

describe("reconnecting", () => {
  it("drops previews, because the deltas missed while away are never replayed", () => {
    const streaming = reduce(empty, { type: "delta", delta: { turn: "t1", run: 1, seq: 0, text: "Step 01" } });
    expect(streaming.previews.t1?.text).toBe("Step 01");
    const back = reduce(streaming, { type: "reconnected" });
    expect(back.previews).toEqual({});
    expect(reduce(back, { type: "reconnected" })).toBe(back);
  });
});
