import { describe, expect, it } from "vitest";
import type { Event } from "../api/types";
import { empty, reduce, type Action, type State } from "./reducer";
import { cronText, plans, routineText, runs, type Page } from "./schedule";

let id = 0;
function ev(type: string, data: Record<string, unknown>, thread = "main", turn: string | null = null, at = 0): Action {
  const event: Event = { id: ++id, session: "main", thread, turn, type, at: at || id, data };
  return { type: "event", event };
}
const bind = (thread: string, bot: string, kind = "main") => ev("thread.bound", { thread: { session: "main", id: thread, bot, parent: null, kind, created_at: 0 } }, thread);
const text = (t: string) => [{ type: "text", text: t }];
const fold = (actions: Action[]): State => actions.reduce(reduce, { ...empty, bots: ["dqx", "brief", "remind", "mail"].map((name) => ({ name, persona: "", model: "", tools: [], memory: name, hosts: [], harness: "dqx", computer: null, label: null, face: null })) });

function ran(thread: string, turn: string, origin: string, asked: string, answer: string, end = "turn.succeeded"): Action[] {
  return [
    ev("turn.queued", { request_id: turn }, thread, turn),
    ev("message.committed", { role: "user", content: text(asked), origin }, thread, turn),
    ...(answer ? [ev("message.committed", { role: "assistant", content: text(answer) }, thread, turn)] : []),
    ...(end ? [ev(end, {}, thread, turn)] : []),
  ];
}

const page = (over: Partial<Page>): Page => ({
  id: "p", revision: 1, edition: 1, goal: "", title: "", summary: "", sections: [], sources: [], changes: [], headline: "", status: "ready", error: "",
  watch: false, archived: false, unread: false, updated: 0, checked: null, ...over,
});

describe("定时任务", () => {
  const state = () => {
    id = 0;
    return fold([
      bind("routine-brief", "brief"),
      ev("timer.armed", { id: "t1", thread: "routine-brief", item: null, due_at: 2000, schedule: "0 0 * * *", input: "早报", status: "armed" }),
      ev("timer.armed", { id: "t2", thread: "main", item: null, due_at: 1500, schedule: null, input: "取消截止前提醒我", status: "armed" }),
      ev("timer.cancelled", { id: "t2" }),
      ev("timer.armed", { id: "t3", thread: "main", item: null, due_at: 1600, schedule: null, input: "下午三点提醒我开会", status: "armed" }),
      bind("watch-site", "remind"),
      ev("watch.added", { id: "w1", thread: "watch-site", item: null, source: { kind: "page", url: "https://example.com", prompt: "写了开放日期就告诉我" }, interval: 86400, status: "active", due: 1800 }),
      bind("item-reply", "mail", "item"),
      ev("item.updated", { id: "i1", session: "main", thread: "item-reply", bot: "mail", title: "等投稿系统的回信", status: "open", state: { kind: "reply" }, revision: 1, created_at: 1, updated_at: 1 }),
      ev("watch.added", { id: "i1", thread: "item-reply", item: "i1", source: { kind: "mail" }, interval: 1800, status: "active", due: 1700 }),
      ev("timer.armed", { id: "t4", thread: "item-reply", item: "i1", due_at: 1650, schedule: null, input: "截止", status: "armed" }),
      ev("item.updated", { id: "i2", session: "main", thread: "item-old", bot: "mail", title: "上个月的事", status: "done", state: {}, revision: 2, created_at: 1, updated_at: 2 }),
      ...ran("routine-brief", "r1", "timer", "Timer due (late by 2 seconds): 早报", "今天 2 个会。\n10:00 周会"),
      ...ran("item-reply", "r2", "item", "Item woke", "", "turn.failed"),
      ...ran("watch-site", "r3", "watch", "Watch changed", "官网写了：28 号照常开放。", ""),
    ]);
  };
  const pages = [
    page({ id: "p1", title: "本周周报", team: { lead: "brief", name: "周报", helpers: [], mode: "page", scope: {}, routine: { name: "", timeZone: "UTC", enabled: true, due: 1900, days: [5], time: "18:00" } } }),
    page({ id: "p2", title: "机票价格", watch: true, headline: "便宜了 ¥120" }),
    page({ id: "p3", title: "收起来的", watch: true, archived: true }),
    page({ id: "p4", title: "一次性的成果页" }),
    { ...page({ id: "p5", title: "汇率那一行" }), observer: { rule: {}, readings: [] } },
  ];

  it("puts every timer, watch, item and page under the bot that runs it, the lead first", () => {
    const got = plans(state(), pages, "dqx");
    expect(got.groups.map((g) => [g.bot, g.plans.map((p) => p.key)])).toEqual([
      ["dqx", ["tt3", "pp2", "pp5"]],
      ["brief", ["pp1", "tt1"]],
      ["remind", ["ww1"]],
      ["mail", ["ii1"]],
    ]);
    expect(got.ended.map((i) => i.id)).toEqual(["i2"]);
    const off = [{ ...pages[1]!, watch: false }];
    expect(plans(state(), off, "dqx").groups).toEqual([expect.objectContaining({ bot: "dqx", plans: [expect.objectContaining({ key: "tt3" })] }), ...plans(state(), [], "dqx").groups.slice(1)]);
    expect(plans(state(), off, "dqx", new Set(["p2"])).groups[0]?.plans.map((p) => p.key)).toEqual(["tt3", "pp2"]);
  });

  it("shows an item's own timer and watch as the item, waking at the earliest of them", () => {
    const mail = plans(state(), [], "dqx").groups.find((g) => g.bot === "mail");
    expect(mail?.plans).toMatchObject([{ kind: "item", next: 1650 }]);
  });

  it("counts an item's next plan review as the time it is looked at again", () => {
    const later = reduce(state(), ev("plan.updated", { item: "i1", goal: "找到工作", steps: [], every: 7, due: 1200, missed: 0, rewrites: 0 }, "item-reply"));
    const mail = plans(later, [], "dqx").groups.find((g) => g.bot === "mail");
    expect(mail?.plans).toMatchObject([{ kind: "item", next: 1200 }]);
  });

  it("gives each plan the last time it ran", () => {
    const all = plans(state(), [], "dqx").groups.flatMap((g) => g.plans);
    const last = (key: string) => all.find((p) => p.key === key);
    expect(last("tt1")).toMatchObject({ last: { text: "今天 2 个会。", state: "done", note: "早报" } });
    expect(last("ii1")).toMatchObject({ last: { text: "", state: "failed", title: "等投稿系统的回信" } });
    expect(last("ww1")).toMatchObject({ last: { state: "doing" } });
    expect(last("tt3")).toMatchObject({ last: null });
  });

  it("lists runs newest first, named by what woke them", () => {
    expect(runs(state()).map((r) => [r.title, r.state])).toEqual([
      ["写了开放日期就告诉我", "doing"],
      ["等投稿系统的回信", "failed"],
      ["早报", "done"],
    ]);
  });

  it("says a cron and a routine in words", () => {
    const next = new Date(2026, 11, 25, 8, 0).getTime() / 1000;
    expect(cronText("0 0 * * *", next)).toBe("每天 08:00");
    expect(cronText("30 10 * * 1-5", next)).toBe("工作日 08:00");
    expect(cronText("0 10 * * 5", next)).toBe("每周五 08:00");
    expect(cronText("CRON_TZ=Asia/Singapore 0 8 * * 5", next)).toBe("每周五 08:00");
    expect(cronText("0 10 1 * *", next)).toBe("每月 25 号 08:00");
    expect(cronText("*/5 * * * *", next)).toBeNull();
    expect(cronText("0 10 * 1 *", next)).toBeNull();
    expect(routineText({ name: "", timeZone: "UTC", enabled: true, due: null, days: [1, 2, 3, 4, 5], time: "09:30" })).toBe("工作日 09:30");
    expect(routineText({ name: "", timeZone: "UTC", enabled: true, due: null, days: [5, 1], time: "18:00" })).toBe("每周一、周五 18:00");
    expect(routineText({ name: "早报", timeZone: "UTC", enabled: true, due: null })).toBe("早报");
  });
});
