import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { Backend } from "../api/client";
import { Rejected, Transient } from "../api/errors";
import type { Event, Interaction, Item, Message, Snapshot, Turn } from "../api/types";
import { InteractionCard, NotificationCard, ToolGroup } from "../components/Cards";
import { MockBackend, loadRecordings } from "../mock/backend";
import { RecentMails } from "../views/Items";
import { describeArgs, readRecent, safeText } from "./describe";
import { terminalStatus } from "./desktop";
import { empty, reduce, type Action } from "./reducer";
import { chatRows, itemGroups, waitingElsewhere, answerable } from "./selectors";
import { Store, type Env } from "./store";
import { BLANK } from "./testing";

const turn = (id: string, thread: string, status: Turn["status"] = "WAITING", at = 1): Turn => ({
  id, session: "main", thread, request_id: `r-${id}`, status, wait: null, runs: 1, error: null, created_at: at, updated_at: at,
});
const card = (id: string, t: string, name = "fetch_url", args: Record<string, unknown> = { url: "http://localhost/a" }, kind = "approval"): Interaction => ({
  id, turn: t, execution_id: `x-${id}`, kind, prompt: { name, arguments: args, policy: "tainted" }, deadline: 2_000_000_000,
});
const item = (id: string, thread: string, over: Partial<Item> = {}): Item => ({
  id, session: "main", thread, bot: "dqx", title: "投递", status: "open", state: { stage: "已投递" }, revision: 1, created_at: 1, updated_at: 1, ...over,
});
const snap = (over: Partial<Snapshot> = {}): Snapshot => ({
  ...BLANK,
  cursor: 10, messages: [], turns: [], interactions: [], tool_runs: [], refused: [], items: [], notifications: [], timers: [], watches: [], ...over,
});
let n = 100;
const ev = (type: string, data: Record<string, unknown>, t: string | null = "t1", thread = "main"): Action => ({
  type: "event",
  event: { id: ++n, session: "main", thread, turn: t, type, at: 5, data } satisfies Event,
});

/** A backend that records what it is asked and lets each test decide how it answers. */
function fake(over: Partial<Backend> = {}) {
  const calls: { what: string; request_id: string; arg?: unknown }[] = [];
  const backend: Backend = {
    snapshot: () => Promise.resolve(snap()),
    events: () => new Promise(() => undefined),
    submit: () => Promise.reject(new Error("unused")),
    assign: () => Promise.reject(new Error("unused")),
    respond: (id, request_id, answer) => (calls.push({ what: `respond:${id}`, request_id, arg: answer.decision }), Promise.resolve({ session: "main", turn: "t1", kind: "answer", request_id })),
    cancel: (t, request_id) => (calls.push({ what: `cancel:${t}`, request_id }), Promise.resolve({ session: "main", turn: t, kind: "cancel", request_id })),
    getItem: () => Promise.reject(new Error("unused")),
    itemAction: () => Promise.reject(new Error("unused")),
    reschedule: () => Promise.reject(new Error("unused")),
    stopWake: () => Promise.reject(new Error("unused")),
    feedback: (id, request_id, reaction) => (calls.push({ what: `feedback:${id}`, request_id, arg: reaction }), Promise.resolve()),
    bots: () => Promise.reject(new Error("unused")),
    createBot: () => Promise.reject(new Error("unused")),
    updateBot: () => Promise.reject(new Error("unused")),
    deleteBot: () => Promise.reject(new Error("unused")),
    setGroup: () => Promise.reject(new Error("unused")),
    tasks: () => Promise.resolve({ pages: [], cursor: 0 }),
    createTask: () => Promise.reject(new Error("unused")),
    changeTask: () => Promise.reject(new Error("unused")),
    taskHistory: () => Promise.reject(new Error("unused")),
    uploadFile: () => Promise.reject(new Error("unused")),
    updateFile: () => Promise.reject(new Error("unused")),
    call: () => Promise.reject(new Error("unused")),
    postGroup: () => Promise.reject(new Error("unused")),
    browserView: () => Promise.reject(new Error("unused")),
    browserInput: () => Promise.reject(new Error("unused")),
    memories: () => Promise.reject(new Error("unused")),
    editMemory: () => Promise.reject(new Error("unused")),
    deleteMemory: () => Promise.reject(new Error("unused")),
    erasure: () => Promise.reject(new Error("unused")),
    eraseMemory: () => Promise.reject(new Error("unused")),
    usage: () => Promise.reject(new Error("unused")),
    ...over,
  };
  let k = 0;
  const env: Env = { now: () => 1, sleep: () => new Promise((r) => setTimeout(r, 0)), requestId: () => `id-${++k}` };
  const store = new Store(backend, () => undefined, env);
  return { backend, store, calls };
}
const settle = () => new Promise((r) => setTimeout(r, 20));
// An open card always has its run in the snapshot: the Turn is still going.
const runOf = (c: Interaction) => ({ execution_id: c.execution_id, turn: c.turn, call_id: `call-${c.id}`, name: c.prompt.name, arguments: c.prompt.arguments ?? {}, replay: "never" as const, state: "AWAITING_APPROVAL" as const, result: null, applied: null });
const withCard = (store: Store, c: Interaction, t = turn("t1", "main")) =>
  store.dispatch({ type: "snapshot", snapshot: snap({ turns: [t], interactions: [c], tool_runs: [runOf(c)] }) });

describe("independent arrangements", () => {
  const timer = (id: string, item: string | null = null) => ({ id, thread: "main", item, due_at: 1_900_000_000, schedule: null, input: "交房租", status: "armed" });
  const watch = (id: string, item: string | null = null) => ({ id, thread: "main", item, source: { kind: "mail", prompt: "面试通知" }, interval: 600, status: "active", due: null, progress: { checked: 3, matches: 0, pending: 1, more: false, through: null, problem: "登录失效" } });
  const withWakes = (store: Store) =>
    store.dispatch({ type: "snapshot", snapshot: snap({ items: [item("i1", "th-i1")], timers: [timer("tm1"), timer("tm2", "i1")], watches: [watch("w1"), watch("w2", "i1")] }) });

  it("lists only item === null and shows them in words, gap included", async () => {
    const { store } = fake();
    withWakes(store);
    const { independentWakes } = await import("./selectors");
    expect(independentWakes(store.getState()).map((w) => (w.kind === "timer" ? w.timer.id : w.watch.id)).sort()).toEqual(["tm1", "w1"]);
    expect(independentWakes(fake().store.getState())).toEqual([]);
  });

  it("stops once per press, removes on the receipt, and retries a lost receipt with the same id", async () => {
    let lost = 1;
    const sent: { id: string; kind: string; request_id: string }[] = [];
    const { store } = fake({
      stopWake: (_s, id, kind, request_id) => {
        sent.push({ id, kind, request_id });
        return lost-- > 0 ? Promise.reject(new Transient("502")) : Promise.resolve({ id, kind });
      },
    });
    withWakes(store);
    store.stopWake("watch", "w1");
    store.stopWake("watch", "w1");
    await vi.waitFor(() => expect(sent.map((s) => s.request_id)).toEqual(["id-1", "id-1"]));
    await settle();
    expect(sent[0]).toMatchObject({ id: "w1", kind: "watch" });
    expect(store.getState().watches.w1).toBeUndefined();
    expect(store.getState().watches.w2).toBeDefined();
    expect(store.getState().commands["wake:w1"]).toBeUndefined();
    // The event arriving after the receipt changes nothing more.
    store.dispatch(ev("watch.ended", { id: "w1", kind: "watch" }, null));
    expect(store.getState().watches.w2).toBeDefined();
  });

  it("timer.cancelled removes a timer and settles its stop; wake_conflict keeps the reason", async () => {
    const { store } = fake({ stopWake: () => Promise.reject(new Rejected(409, { code: "wake_conflict", message: "ended" })) });
    withWakes(store);
    store.dispatch(ev("timer.cancelled", { id: "tm1", kind: "timer" }, null));
    expect(store.getState().timers.tm1).toBeUndefined();
    store.stopWake("watch", "w1");
    await settle();
    expect(store.getState().commands["wake:w1"]).toMatchObject({ phase: "conflict" });
    expect(store.getState().commands["wake:w1"]?.message).toContain("已经结束");
  });
});

describe("answering a card", () => {
  it("sends one request however many times the button is pressed", async () => {
    const { store, calls } = fake();
    const c = card("c1", "t1");
    withCard(store, c);
    store.respond(c, { decision: "deny" });
    store.respond(c, { decision: "deny" });
    store.respond(c, { decision: "approve" });
    await settle();
    expect(calls).toHaveLength(1);
    expect(calls[0]?.arg).toBe("deny");
  });

  it("says accepted, not done, until the server closes the card", async () => {
    const { store } = fake();
    const c = card("c1", "t1");
    withCard(store, c);
    store.respond(c, { decision: "approve" });
    await settle();
    expect(store.getState().commands["respond:c1"]?.phase).toBe("accepted");
    expect(store.getState().interactions.c1).toBeDefined();
    store.dispatch(ev("interaction.resolved", { id: "c1", answer: { decision: "approve" }, request_id: "id-1" }));
    expect(store.getState().commands["respond:c1"]).toBeUndefined();
    expect(store.getState().interactions.c1).toBeUndefined();
    expect(store.getState().closed["t1:call-c1"]).toBe("approve");
  });

  it("retries a lost receipt with the same request id, and the offline retry too", async () => {
    let attempts = 0;
    const seen: string[] = [];
    const { store } = fake({
      respond: (_i, request_id) => {
        seen.push(request_id);
        return ++attempts < 3 ? Promise.reject(new TypeError("offline")) : Promise.resolve({ session: "main", turn: "t1", kind: "answer", request_id });
      },
    });
    const c = card("c1", "t1");
    withCard(store, c);
    store.respond(c, { decision: "approve" });
    await vi.waitFor(() => expect(seen).toEqual(["id-1", "id-1", "id-1"]));
    await settle();
    expect(store.getState().commands["respond:c1"]?.phase).toBe("accepted");
  });

  it("after giving up, a retry keeps the id for the same answer and takes a new one for another", async () => {
    const seen: string[] = [];
    let down = true;
    const { store } = fake({
      respond: (_i, request_id) => {
        seen.push(request_id);
        return down ? Promise.reject(new Transient("502")) : Promise.resolve({ session: "main", turn: "t1", kind: "answer", request_id });
      },
    });
    const c = card("c1", "t1");
    withCard(store, c);
    store.respond(c, { decision: "approve" });
    await new Promise((r) => setTimeout(r, 80));
    expect(store.getState().commands["respond:c1"]?.phase).toBe("failed");
    down = false;
    store.respond(c, { decision: "approve" });
    await settle();
    expect(new Set(seen)).toEqual(new Set(["id-1"]));
  });

  it("shows another device's answer as read-only and does not resend", async () => {
    const { store } = fake({ respond: () => Promise.reject(new Rejected(409, { code: "interaction_already_answered", message: "x" })) });
    const c = card("c1", "t1");
    withCard(store, c);
    store.respond(c, { decision: "approve" });
    await settle();
    const cmd = store.getState().commands["respond:c1"];
    expect(cmd?.phase).toBe("conflict");
    expect(cmd?.message).toContain("已经处理过");
    store.respond(c, { decision: "deny" });
    await settle();
    expect(store.getState().commands["respond:c1"]?.request_id).toBe(cmd?.request_id);
  });
});

describe("stopping", () => {
  it("is accepted first and done when turn.cancelled arrives", async () => {
    const { store, calls } = fake();
    store.dispatch({ type: "snapshot", snapshot: snap({ turns: [turn("t1", "main", "RUNNING")] }) });
    store.stop("t1");
    store.stop("t1");
    await settle();
    expect(calls).toHaveLength(1);
    expect(store.getState().commands["cancel:t1"]?.phase).toBe("accepted");
    expect(store.getState().turns.t1).toBeDefined();
    store.dispatch(ev("turn.cancelled", {}));
    expect(store.getState().turns.t1).toBeUndefined();
    expect(store.getState().commands["cancel:t1"]).toBeUndefined();
  });

  it("explains a closed Turn", async () => {
    const { store } = fake({ cancel: () => Promise.reject(new Rejected(409, { code: "turn_closed", message: "x" })) });
    store.dispatch({ type: "snapshot", snapshot: snap({ turns: [turn("t1", "main", "RUNNING")] }) });
    store.stop("t1");
    await settle();
    expect(store.getState().commands["cancel:t1"]?.message).toBe("这件事已经结束了。");
  });
});

describe("items", () => {
  it("pauses with the revision on screen and takes the server's item", async () => {
    let asked: unknown[] = [];
    const { store } = fake({
      itemAction: (id, action, request_id, rev) => ((asked = [id, action, request_id, rev]), Promise.resolve(item("i1", "th", { status: "paused", revision: 2 }))),
    });
    store.dispatch({ type: "snapshot", snapshot: snap({ items: [item("i1", "th")] }) });
    store.itemAction(item("i1", "th"), "pause");
    await settle();
    expect(asked).toEqual(["i1", "pause", "id-1", 1]);
    expect(store.getState().items.i1?.status).toBe("paused");
    expect(store.getState().commands["item:i1"]).toBeUndefined();
  });

  it("a stale revision refreshes the item, keeps the reason, and lets the owner decide again", async () => {
    let tries = 0;
    const { store } = fake({
      itemAction: (_id, _a, _r, rev) =>
        ++tries === 1 ? Promise.reject(new Rejected(409, { code: "item_conflict", message: "x" })) : Promise.resolve(item("i1", "th", { status: "paused", revision: rev + 1 })),
      getItem: () => Promise.resolve(item("i1", "th", { revision: 3 })),
    });
    store.dispatch({ type: "snapshot", snapshot: snap({ items: [item("i1", "th")] }) });
    store.itemAction(item("i1", "th"), "pause");
    await settle();
    expect(store.getState().items.i1?.revision).toBe(3);
    expect(store.getState().commands["item:i1"]?.phase).toBe("conflict");
    // The refusal does not lock the controls: a second try against the fresh revision goes out.
    store.itemAction(store.getState().items.i1!, "pause");
    await settle();
    expect(tries).toBe(2);
    expect(store.getState().items.i1?.status).toBe("paused");
    expect(store.getState().commands["item:i1"]).toBeUndefined();
  });

  it("a paused item whose accepted Turn still asks stays under 等你", () => {
    const s = reduce(empty, {
      type: "snapshot",
      snapshot: snap({ items: [item("i1", "th", { status: "paused" })], turns: [turn("t1", "th")], interactions: [card("c1", "t1")] }),
    });
    const g = itemGroups(s);
    expect(g.waiting.map((v) => v.item.id)).toEqual(["i1"]);
    expect(g.waiting[0]?.nextWake).toBeNull();
  });

  it("watch.progress without progress keeps the last known progress", () => {
    const progress = { checked: 2, pending: 0, more: false, through: 99, problem: null };
    const watch = { id: "w9", item: "i1", thread: "th", source: {}, interval: 60, status: "active", due: 10, progress };
    let s = reduce(empty, { type: "snapshot", snapshot: snap({ watches: [watch] }) });
    s = reduce(s, ev("watch.progress", { id: "w9", due: 30 }));
    expect(s.watches.w9?.progress).toEqual(progress);
    expect(s.watches.w9?.due).toBe(30);
  });

  it("reschedule sends the revision and offset, and a stale revision overwrites nothing", async () => {
    let asked: unknown[] = [];
    const first = fake({
      reschedule: (id, request_id, rev, deadline) => ((asked = [id, request_id, rev, deadline]), Promise.resolve(item("i1", "th", { revision: 2, state: { kind: "reply", deadline } }))),
    });
    first.store.dispatch({ type: "snapshot", snapshot: snap({ items: [item("i1", "th")] }) });
    first.store.reschedule(item("i1", "th"), "2026-12-18T15:00:00+08:00");
    await settle();
    expect(asked).toEqual(["i1", "id-1", 1, "2026-12-18T15:00:00+08:00"]);
    expect(first.store.getState().items.i1?.revision).toBe(2);

    const stale = fake({
      reschedule: () => Promise.reject(new Rejected(409, { code: "item_conflict", message: "x" })),
      getItem: () => Promise.resolve(item("i1", "th", { revision: 5, state: { kind: "reply", deadline: "2026-12-30T09:00:00+08:00" } })),
    });
    stale.store.dispatch({ type: "snapshot", snapshot: snap({ items: [item("i1", "th")] }) });
    stale.store.reschedule(item("i1", "th"), "2026-12-18T15:00:00+08:00");
    await settle();
    expect(stale.store.getState().items.i1?.state.deadline).toBe("2026-12-30T09:00:00+08:00");
  });

  it("watch.progress updates a known watch and watch.ended removes it", () => {
    const watch = { id: "i1", item: "i1", thread: "th", source: {}, interval: 60, status: "active", due: 10 };
    let s = reduce(empty, { type: "snapshot", snapshot: snap({ watches: [watch] }) });
    const progress = { checked: 2, pending: 0, more: false, through: 99, problem: null };
    s = reduce(s, ev("watch.progress", { id: "i1", progress, due: 20 }));
    expect(s.watches.i1?.progress).toEqual(progress);
    expect(s.watches.i1?.due).toBe(20);
    s = reduce(s, ev("watch.progress", { id: "nope", progress }));
    expect(Object.keys(s.watches)).toEqual(["i1"]);
    s = reduce(s, ev("watch.ended", { id: "i1" }));
    expect(s.watches).toEqual({});
  });

  it("ignores an older revision and an event without an id", () => {
    let s = reduce(empty, { type: "snapshot", snapshot: snap({ items: [item("i1", "th", { revision: 4, title: "新" })] }) });
    s = reduce(s, ev("item.updated", { ...item("i1", "th", { revision: 2, title: "旧" }) }));
    s = reduce(s, ev("item.updated", { title: "no id" }));
    s = reduce(s, ev("timer.armed", {}));
    expect(s.items.i1?.title).toBe("新");
  });

  it("groups by who is holding things up, and wakes nothing while paused", () => {
    const s = reduce(empty, {
      type: "snapshot",
      snapshot: snap({
        items: [item("a", "ta"), item("b", "tb", { status: "paused" }), item("c", "tc", { status: "done" })],
        turns: [turn("t1", "ta")],
        interactions: [card("c1", "t1")],
        timers: [{ id: "tm", thread: "tb", item: "b", due_at: 99, schedule: null, input: null, status: "armed" }],
      }),
    });
    const g = itemGroups(s);
    expect(g.waiting.map((v) => v.item.id)).toEqual(["a"]);
    expect(g.active.map((v) => [v.item.id, v.nextWake])).toEqual([["b", null]]);
    expect(g.ended.map((v) => v.item.id)).toEqual(["c"]);
  });
});

describe("what the chat shows", () => {
  it("lists every open card of a Turn, not only the one it names", () => {
    const s = reduce(empty, {
      type: "snapshot",
      snapshot: snap({ turns: [{ ...turn("t1", "main"), wait: { kind: "approval", interaction: "c1", deadline: null } }], interactions: [card("c1", "t1"), card("c2", "t1", "fetch_url", { url: "http://localhost/b" })] }),
    });
    expect(chatRows(s, "main").filter((r) => r.kind === "card")).toHaveLength(2);
  });

  it("finds cards waiting in an item's thread from the main chat", () => {
    const s = reduce(empty, {
      type: "snapshot",
      snapshot: snap({ items: [item("i1", "th")], turns: [turn("t2", "th")], interactions: [card("c9", "t2"), { ...card("d1", "t2", "child", {}, "delegation") }] }),
    });
    const there = waitingElsewhere(s, "main");
    expect(there.map((e) => [e.card.id, e.item?.id])).toEqual([["c9", "i1"]]);
    expect(waitingElsewhere(s, "th")).toEqual([]);
    expect(answerable(card("d1", "t2", "child", {}, "delegation"))).toBe(false);
  });

  it("rebuilds tool rows from messages after the Turn is gone, and never mixes call ids across Turns", () => {
    const m = (id: number, t: string, role: "user" | "assistant", content: Message["content"]): Message & { at: number } => ({ id, thread: "main", turn: t, role, content, origin: null, at: id });
    const s = reduce(empty, {
      type: "snapshot",
      snapshot: snap({
        messages: [
          m(1, "t1", "assistant", [{ type: "tool_use", id: "call_1", name: "mail_search", input: { query: "hr" } }]),
          m(2, "t1", "user", [{ type: "tool_result", tool_use_id: "call_1", content: "ok", is_error: false }]),
          m(3, "t2", "assistant", [{ type: "tool_use", id: "call_1", name: "fetch_url", input: { url: "http://localhost/x" } }]),
          m(4, "t2", "user", [{ type: "tool_result", tool_use_id: "call_1", content: "denied", is_error: true }]),
        ],
      }),
    });
    const tools = chatRows(s, "main").flatMap((r) => (r.kind === "tools" ? r.calls : []));
    expect(tools.map((c) => [c.name, c.state, c.result?.content])).toEqual([["mail_search", "SUCCEEDED", "ok"], ["fetch_url", "FAILED", "denied"]]);
  });

  it("ignores events it does not know", () => {
    const before = reduce(empty, { type: "snapshot", snapshot: snap() });
    const after = reduce(before, ev("future.thing", { x: 1 }));
    expect({ ...after, cursor: 0 }).toEqual({ ...before, cursor: 0 });
  });
});

describe("what a card says", () => {
  it("track_reply shows the day, weekday, zone, the whole draft, and that it is not yet in effect", () => {
    const html = renderToStaticMarkup(
      <InteractionCard
        card={card("c1", "t1", "track_reply", {
          title: "等面试回信", prompt: "对方给出面试时间", deadline: "2026-12-18T15:00:00+08:00", weekday: 5, every_s: 600,
          draft_to: "hr@localhost", draft_subject: "跟进", draft_body: "您好\n想确认一下时间",
        })}
        command={undefined}
        item={null}
        onAnswer={() => undefined}
        onStop={() => undefined}
      />,
    );
    expect(html).toContain("周五");
    expect(html).toContain("UTC+08:00");
    expect(html).toContain("等一封回信");
    expect(html).toContain("对方给出面试时间");
    expect(html).toContain("想确认一下时间");
    expect(html).toContain("不会发送");
    expect(html).toContain("还没有生效");
    expect(html).toContain("每 10 分钟");
    expect(html).not.toContain("draft_body");
  });

  it("shows recipient, subject and the whole body as plain text, other fields folded", () => {
    const body = `第一行\n${"很长的正文".repeat(80)}<script>alert(1)</script>`;
    const html = renderToStaticMarkup(
      <InteractionCard
        card={card("c1", "t1", "mail_send", { to: "hr@localhost", subject: "Re: 面试", body, cc: "a@localhost", note: "n" })}
        command={undefined}
        item={item("i1", "th", { title: "求职" })}
        onAnswer={() => undefined}
        onStop={() => undefined}
      />,
    );
    expect(html).toContain("把邮件发给 hr@localhost？");
    expect(html).toContain("Re: 面试");
    expect(html).toContain("很长的正文".repeat(80));
    expect(html).toContain("&lt;script&gt;");
    expect(html).not.toContain("<script>");
    expect(html).toContain("事项「求职」");
    expect(html).toContain("OK，发出去");
    expect(html).toContain("不发");
    expect(html).not.toContain("<a ");
  });

  it("gives a delegation or a browser hand-off no approve button", () => {
    for (const kind of ["delegation", "handoff", "mystery"]) {
      const html = renderToStaticMarkup(
        <InteractionCard card={card("c1", "t1", "x", {}, kind)} command={undefined} item={null} onAnswer={() => undefined} onStop={() => undefined} />,
      );
      expect(html).not.toContain("OK，");
      expect(html).not.toContain("没发生");
    }
  });

  it("draws a browser hand-off as the server sends it, without arguments, and leads to the browser", () => {
    const handoff: Interaction = { ...card("c1", "t1", "hand_over", {}, "handoff"), prompt: { name: "hand_over", reason: "要登录", url: "/api/browser/c1" } };
    const html = renderToStaticMarkup(<InteractionCard card={handoff} command={undefined} item={null} onAnswer={() => undefined} onStop={() => undefined} />);
    expect(html).toContain("要登录");
    expect(html).toContain('href="#/browser/c1"');
  });

  it("says a hand-out in words, with the bot's name as the owner knows it", () => {
    const ask = card("c1", "t1", "delegate", { to: "calendar", task: "查周五", wait: true });
    const html = renderToStaticMarkup(<InteractionCard card={ask} command={undefined} item={null} onAnswer={() => undefined} onStop={() => undefined} />);
    expect(html).toContain("<dt>交给</dt><dd>日程 bot</dd>");
    expect(html).toContain("等它办完再往下");
    expect(html).not.toContain("收件人");
  });

  it("asks a check card without defaults and warns before a retry", () => {
    const html = renderToStaticMarkup(
      <InteractionCard card={card("c1", "t1", "mail_send", { to: "a@localhost" }, "reconcile")} command={undefined} item={null} onAnswer={() => undefined} onStop={() => undefined} />,
    );
    expect(html).toContain("没发生，可以重试");
    expect(html).toContain("已经发生了");
    expect(html).toContain("拿不准就先不选");
    expect(html).not.toContain("autofocus");
  });

  it("locks the buttons while a command is in flight", () => {
    const html = renderToStaticMarkup(
      <InteractionCard
        card={card("c1", "t1")}
        command={{ key: "respond:c1", request_id: "a", payload: JSON.stringify({ decision: "deny" }), phase: "accepted" }}
        item={null}
        onAnswer={() => undefined}
        onStop={() => undefined}
      />,
    );
    expect(html.match(/disabled/g)?.length).toBeGreaterThanOrEqual(2);
    expect(html).toContain("还不是做完了");
  });

  it("renders tool results folded and long ones behind a disclosure", () => {
    const html = renderToStaticMarkup(
      <ToolGroup calls={[{ key: "k", name: "fetch_url", args: { url: "http://localhost/a" }, state: "SUCCEEDED", result: { content: "x".repeat(900), is_error: false }, closed: null }]} />,
    );
    expect(html).toContain("共 900 字");
    expect(html).not.toContain("<details class=\"tools\" open");
  });

  it("renders a proactive message with its three answers", () => {
    const html = renderToStaticMarkup(
      <NotificationCard note={{ id: "n1", item: "i1", title: "新邮件", summary: "星河回复了", source: null, reaction: null }} why="紧急" item={item("i1", "th")} command={undefined} onReact={() => undefined} />,
    );
    expect(html).toContain("有用");
    expect(html).toContain("没用");
    expect(html).toContain("这类以后别发");
    expect(html).toContain("为什么现在发");
  });

  it("shows the item's latest result under an older proactive message without rewriting it", () => {
    const html = renderToStaticMarkup(
      <NotificationCard
        note={{ id: "n1", item: "i1", title: "", summary: "正在保存你批准的草稿，未发送", source: null, reaction: null }}
        why={null}
        item={item("i1", "th", { status: "done", state: { kind: "reply", stage: "已存草稿，未发送" } })}
        command={undefined}
        onReact={() => undefined}
      />,
    );
    expect(html).toContain("正在保存你批准的草稿，未发送");
    expect(html).toContain("上面是当时的消息。事项最新：已结束 · 已存草稿，未发送");
  });

  it("lists recently judged mails folded, subject only, and tolerates old snapshots", () => {
    const recent = [{ id: "m1", subject: "面试安排", relevant: true }, { id: "m2", subject: "订阅周报", relevant: false }, { id: 3, subject: "bad" }];
    const html = renderToStaticMarkup(<RecentMails mails={readRecent(recent)} />);
    expect(html).toContain("最近判断过的 2 封邮件");
    expect(html).toContain("当时判为符合");
    expect(html).toContain("当时判为不符合，略过");
    expect(html).toContain("是当时的判断");
    expect(html).not.toContain("<details class=\"more recent-mails\" open");
    expect(readRecent(Array.from({ length: 7 }, (_, i) => ({ id: `m${i}`, subject: "s", relevant: false })))).toHaveLength(5);
    // Snapshots from before `recent` existed, or junk, show nothing.
    expect(readRecent(undefined)).toEqual([]);
    expect(readRecent("x")).toEqual([]);
    expect(renderToStaticMarkup(<RecentMails mails={readRecent(undefined)} />)).toBe("");
    expect(renderToStaticMarkup(<RecentMails mails={readRecent([{ id: "m", subject: "‮x", relevant: true }])} />)).toContain("⟦U+202E⟧x");
  });
});

describe("text safety", () => {
  it("makes direction overrides and zero-width characters visible", () => {
    expect(safeText("a‮b​c")).toBe("a⟦U+202E⟧b⟦U+200B⟧c");
  });
  it("puts known fields first and keeps the rest", () => {
    const { primary, other } = describeArgs({ x: 1, body: "b", to: "t", subject: "s" });
    expect(primary.map((f) => f.label)).toEqual(["收件人", "主题", "正文"]);
    expect(other.map((f) => f.label)).toEqual(["x"]);
  });
});

describe("approval flow on the mock", () => {
  const recordings = loadRecordings();
  async function ready() {
    const backend = new MockBackend(recordings, { speed: Infinity, latency: 0 });
    let k = 0;
    const env: Env = { now: () => 1, sleep: () => new Promise((r) => setTimeout(r, 1)), requestId: () => `m-${++k}` };
    const store = new Store(backend, () => undefined, env);
    const stop = store.start();
    await settle();
    return { backend, store, stop };
  }
  /** The replay takes many short sleeps, and a busy machine stretches each: wait for the card itself. */
  const card = (store: Store) => vi.waitFor(() => expect(Object.values(store.getState().interactions)).not.toHaveLength(0));

  it.skipIf(!recordings.approval)("waits at a card, then goes on after the answer, and a reloaded page finds the card again", async () => {
    const { store, stop, backend } = await ready();
    store.send("请审批");
    await card(store);
    const first = Object.values(store.getState().interactions)[0];
    expect(first?.kind).toBe("approval");
    // A page opened later gets the open card from the snapshot.
    const second = new Store(backend, () => undefined);
    second.dispatch({ type: "snapshot", snapshot: await backend.snapshot() });
    expect(Object.keys(second.getState().interactions)).toEqual([first?.id]);

    store.respond(first as Interaction, { decision: "approve" });
    await vi.waitFor(() => expect(Object.values(store.getState().interactions)[0]?.id).not.toBe(first?.id));
    stop();
  });

  it.skipIf(!recordings.approval)("refuses an answer the recording does not hold, out loud", async () => {
    const { store, stop } = await ready();
    store.send("请审批");
    await card(store);
    const first = Object.values(store.getState().interactions)[0] as Interaction;
    store.respond(first, { decision: "deny" });
    await settle();
    expect(store.getState().commands[`respond:${first.id}`]?.message).toContain("mock");
    stop();
  });

  it.skipIf(!recordings.approval)("a card another device answered turns read-only without a second request", async () => {
    const { store, stop, backend } = await ready();
    store.send("请审批");
    await card(store);
    const first = Object.values(store.getState().interactions)[0] as Interaction;
    backend.answeredElsewhere();
    store.respond(first, { decision: "approve" });
    await settle();
    expect(store.getState().commands[`respond:${first.id}`]?.phase).toBe("conflict");
    stop();
  });
});

describe("a helper's own chat", () => {
  it("is bound to the helper before its first message, and only once", async () => {
    const order: string[] = [];
    const { store } = fake({
      assign: (session, thread, request_id, bot) => (order.push(`assign:${thread}:${bot}`), Promise.resolve({ session, id: thread, bot, parent: null, kind: "chat", created_at: 1 })),
      submit: (_s, thread) => (order.push(`submit:${thread}`), Promise.resolve({ turn: turn("t9", thread, "QUEUED") })),
    });
    store.send("下周二有空吗", "dm-calendar");
    await settle();
    store.send("那周三呢", "dm-calendar");
    await settle();
    expect(order).toEqual(["assign:dm-calendar:calendar", "submit:dm-calendar", "submit:dm-calendar"]);
    expect(store.getState().threads["dm-calendar"]?.bot).toBe("calendar");
  });

  it("is not bound when the message goes to the main chat", async () => {
    const order: string[] = [];
    const { store } = fake({
      assign: () => (order.push("assign"), Promise.reject(new Error("unused"))),
      submit: (_s, thread) => (order.push(`submit:${thread}`), Promise.resolve({ turn: turn("t9", thread, "QUEUED") })),
    });
    store.send("hi");
    await settle();
    expect(order).toEqual(["submit:main"]);
  });
});

it("distinguishes project file input from typing in a window in the desktop history", () => {
  const render = (args: Record<string, unknown>) => renderToStaticMarkup(
    <ToolGroup calls={[{ key: "step", name: "cloud_desktop", args, state: "SUCCEEDED", result: null, closed: null }]} />,
  );
  const typing = { action: "typing", text: "print(42)" };
  const file = render({ ...typing, project: "demo", path: "src/main.py" });
  expect(file).toContain("写入 main.py");
  expect(file).toContain("src/main.py");
  expect(file).toContain("查看写入内容");
  expect(file).not.toContain("输入文字");
  expect(render(typing)).toContain("输入文字");
});

it("does not report an uncertain command as still running or take a log line as its status", () => {
  const call = { key: "step", name: "cloud_desktop", args: { action: "run", project: "demo" }, closed: null };
  expect(terminalStatus({ ...call, state: "UNKNOWN", result: null })).toBe("结果不明");
  const result = { content: "dqx-job-demo running in background. Use job for logs", is_error: false };
  expect(terminalStatus({ ...call, state: "SUCCEEDED", result })).toBe("后台");
  expect(terminalStatus({ ...call, state: "SUCCEEDED", result: { ...result, content: "exit 0\n" + result.content } })).toBe("完成");
});
