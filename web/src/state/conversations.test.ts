import { describe, expect, it } from "vitest";
import type { Bot, Event, Interaction, Snapshot, Thread, Turn } from "../api/types";
import { conversations, filtered, lastIdOf, shortTime, threadsOf } from "./conversations";
import { empty, GROUP, reduce, type State } from "./reducer";
import { BLANK } from "./testing";

const thread = (id: string, bot: string, kind = "chat", parent: string | null = null): Thread => ({ session: "main", id, bot, parent, kind, created_at: 1 });
const turn = (id: string, on: string, status: Turn["status"] = "WAITING"): Turn => ({
  id, session: "main", thread: on, request_id: `r-${id}`, status, wait: null, runs: 1, error: null, created_at: 1, updated_at: 1,
});
const said = (id: number, on: string, t: string, role: "user" | "assistant", text: string, at = 100) => ({
  id, thread: on, turn: t, role, content: [{ type: "text" as const, text }], origin: role === "user" ? ("owner" as const) : null, at,
});
const card = (id: string, t: string): Interaction => ({ id, turn: t, execution_id: `x-${id}`, kind: "approval", prompt: { name: "mail_send", arguments: { to: "a@example" } }, deadline: null });
const bot = (name: string): Bot => ({ name, persona: "", model: "m", tools: [], memory: name, hosts: [], harness: "dqx", computer: null, label: null, face: null });

function world(): State {
  const snapshot: Snapshot = {
    ...BLANK,
    cursor: 50,
    messages: [
      said(1, "main", "a", "user", "早"),
      said(2, "main", "a", "assistant", "早，今天有三件事"),
      said(3, "dm-calendar", "b", "user", "周二有空吗"),
      said(4, "dm-calendar", "b", "assistant", "下午三点后有空", 200),
      said(5, "job-1", "c", "assistant", "查好了：两家都有房"),
    ],
    turns: [turn("d", "item-1")],
    interactions: [card("k1", "d")],
    tool_runs: [], refused: [],
    items: [],
    notifications: [],
    timers: [],
    watches: [],
    bots: [bot("dqx"), bot("calendar"), bot("research")],
    threads: [thread("main", "dqx"), thread("dm-calendar", "calendar"), thread("job-1", "research", "child", "main"), thread("item-1", "calendar", "item")],
  };
  return reduce(empty, { type: "snapshot", snapshot });
}

describe("消息's list", () => {
  it("puts the main bot first, then the rest by their latest message", () => {
    const list = conversations(world(), {});
    expect(list.map((c) => c.key)).toEqual(["main", "dm-research", "dm-calendar", GROUP]);
  });

  it("gathers a helper's items and handed-over work into its chat", () => {
    const state = world();
    expect(threadsOf(state, "calendar", "dqx")).toEqual(["dm-calendar", "item-1"]);
    const research = conversations(state, {}).find((c) => c.bot === "research");
    expect(research?.preview).toBe("查好了：两家都有房");
  });

  it("says what waits for the owner in the chat it belongs to", () => {
    const calendar = conversations(world(), {}).find((c) => c.bot === "calendar");
    expect(calendar?.asks.map((c) => c.id)).toEqual(["k1"]);
    expect(calendar?.at).toBe(200);
  });

  it("counts replies after the read mark, and none for a chat never opened", () => {
    const state = world();
    expect(conversations(state, {}).every((c) => c.unread === 0)).toBe(true);
    const list = conversations(state, { main: 1, "dm-calendar": 4 });
    expect(list.find((c) => c.key === "main")?.unread).toBe(1);
    expect(list.find((c) => c.key === "dm-calendar")?.unread).toBe(0);
    expect(lastIdOf(state, "dm-calendar")).toBe(4);
  });

  it("filters to chats waiting for the owner, or with something new", () => {
    const list = conversations(world(), { main: 1 });
    expect(filtered(list, "asks").map((c) => c.key)).toEqual(["dm-calendar"]);
    expect(filtered(list, "unread").map((c) => c.key)).toEqual(["main"]);
    expect(filtered(list, "all")).toHaveLength(4);
  });

  it("learns the time of a message from its event", () => {
    const event: Event = { id: 60, session: "main", thread: "dm-research", turn: "e", type: "message.committed", at: 300, data: { role: "assistant", content: [{ type: "text", text: "好了" }], origin: null } };
    const state = reduce(world(), { type: "event", event });
    expect(conversations(state, {}).find((c) => c.bot === "research")?.at).toBe(300);
  });
});

describe("times in the list", () => {
  const at = (y: number, mo: number, d: number, h = 9, mi = 5) => new Date(y, mo - 1, d, h, mi).getTime() / 1000;
  const now = at(2026, 12, 20, 18);
  it("shows the hour today, 昨天, the weekday this week, else the date", () => {
    expect(shortTime(at(2026, 12, 20), now)).toBe("09:05");
    expect(shortTime(at(2026, 12, 19), now)).toBe("昨天");
    expect(shortTime(at(2026, 12, 16), now)).toBe("周三");
    expect(shortTime(at(2026, 12, 1), now)).toBe("12/1");
  });
});
