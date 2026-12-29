import { describe, expect, it } from "vitest";
import type { Bot, Snapshot, Thread } from "../api/types";
import { isKit } from "../views/Helpers";
import { briefOf, confirmsOf, pluginsOf, wakesOf } from "./card";
import { empty, reduce } from "./reducer";
import { BLANK } from "./testing";

const bot = (name: string, over: Partial<Bot> = {}): Bot => ({ name, persona: "", model: "m", tools: [], memory: name, hosts: [], harness: "dqx", computer: null, label: null, face: null, ...over });
const thread = (id: string, b: string): Thread => ({ session: "main", id, bot: b, parent: null, kind: "chat", created_at: 1 });

describe("a helper's card", () => {
  it("names plugins as 插件 does, leaving out what every bot has", () => {
    expect(pluginsOf(["mail_read", "calendar_list", "recall", "remember", "browser_open"])).toEqual(["邮箱", "日历", "浏览器"]);
    expect(pluginsOf(["recall", "read_file"])).toEqual([]);
  });

  it("says what always waits for the owner, once each, from the gate's table", () => {
    expect(confirmsOf(["mail_read", "mail_send", "calendar_create", "calendar_delete"])).toBe("发信、改日历之前");
    expect(confirmsOf(["fetch_url", "recall"])).toBe("");
  });

  it("shows only what the owner wrote, never a built-in English prompt", () => {
    expect(briefOf(bot("a", { persona: "Your name is 「论文 bot」. Your job: 找论文\n\n先给结论" }))).toBe("先给结论");
    expect(briefOf(bot("research", { persona: "You look things up on the web." }))).toBe("");
  });

  it("counts a timer or watch toward the bot whose thread it wakes; a thread nobody claimed is the main bot's", () => {
    const snapshot: Snapshot = {
      ...BLANK,
      cursor: 1, messages: [], turns: [], interactions: [], tool_runs: [], refused: [], items: [], notifications: [],
      timers: [
        { id: "a", thread: "dm-calendar", item: null, due_at: 10, schedule: null, input: "交房租", status: "armed" },
        { id: "b", thread: "loose", item: null, due_at: 10, schedule: null, input: "喝水", status: "armed" },
        { id: "c", thread: "dm-calendar", item: null, due_at: 10, schedule: null, input: "过期了", status: "fired" },
      ],
      watches: [{ id: "w", item: null, thread: "dm-calendar", source: { kind: "page" }, interval: 60, status: "active", due: null }],
      bots: [bot("dqx"), bot("calendar")],
      threads: [thread("main", "dqx"), thread("dm-calendar", "calendar")],
    };
    const state = reduce(empty, { type: "snapshot", snapshot });
    const mine = wakesOf(state, "calendar", "dqx");
    expect(mine.timers.map((t) => t.id)).toEqual(["a"]);
    expect(mine.watches.map((w) => w.id)).toEqual(["w"]);
    expect(wakesOf(state, "dqx", "dqx").timers.map((t) => t.id)).toEqual(["b"]);
  });
});

describe("导入朋友分享的", () => {
  it("tells a team file from a template bundle by what is inside", () => {
    expect(isKit(JSON.stringify({ format: "dqx-kit-1", title: "t" }))).toBe(true);
    expect(isKit(JSON.stringify({ format: "nuphos-bundle-1" }))).toBe(false);
    expect(isKit("PK\u0003\u0004")).toBe(false);
    expect(isKit("")).toBe(false);
  });
});
