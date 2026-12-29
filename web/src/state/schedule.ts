import type { Routine, Task, TaskMore } from "../api/pages";
import type { Item, Timer, Watch } from "../api/types";
import type { State } from "./reducer";
import { itemOfThread, reviews, taskTitle, textOf } from "./selectors";

/** A page as the list serves it: the projection carries the team, its routine, and a 盯一行 page's observer. */
export type Page = Task & TaskMore & { observer?: unknown };

/** One time something woke on its own (a timer, a watch, an item), and what came of it. */
export interface Run {
  key: string;
  thread: string;
  turn: string;
  at: number;
  /** What it was for: the item's title, the timer's note, the watch's purpose. */
  title: string;
  /** The first line of the answer; empty while it runs or when it failed without one. */
  text: string;
  state: "doing" | "done" | "failed";
  /** A timer's own words, to tell apart timers that share a thread. */
  note: string | null;
}

/** Something that runs on its own clock, under the bot that runs it. */
export type Plan =
  | { kind: "timer"; key: string; bot: string; timer: Timer; last: Run | null }
  | { kind: "watch"; key: string; bot: string; watch: Watch; last: Run | null }
  | { kind: "item"; key: string; bot: string; item: Item; next: number | null; last: Run | null }
  | { kind: "page"; key: string; bot: string; page: Page; routine: Routine | null };

export interface Plans {
  groups: { bot: string; plans: Plan[] }[];
  /** Items that are done or dropped, newest first. */
  ended: Item[];
}

const WOKEN = new Set(["timer", "watch", "item"]);
const TIMER_TEXT = /^Timer due \(late by \d+ seconds\): ([\s\S]*)$/;

/** Every time something woke on its own, newest first. */
export function runs(state: State): Run[] {
  const out: Run[] = [];
  for (const m of state.messages) {
    if (m.role !== "user" || !m.origin || !WOKEN.has(m.origin)) continue;
    const turn = state.turns[m.turn];
    const note = m.origin === "timer" ? (TIMER_TEXT.exec(textOf(m.content))?.[1]?.trim() ?? null) : null;
    let text = "";
    for (const r of state.messages) if (r.turn === m.turn && r.role === "assistant" && textOf(r.content)) text = textOf(r.content);
    const status = turn?.status;
    const ran: Run["state"] = status === "FAILED" ? "failed" : status && status !== "SUCCEEDED" && status !== "CANCELLED" ? "doing" : "done";
    out.push({
      key: `r${m.id}`,
      thread: m.thread,
      turn: m.turn,
      at: state.said[m.id] ?? turn?.created_at ?? 0,
      title: runTitle(state, m.thread, note),
      text: firstLine(text),
      state: ran,
      note,
    });
  }
  return out.sort((a, b) => b.at - a.at);
}

function runTitle(state: State, thread: string, note: string | null): string {
  const item = itemOfThread(state, thread);
  if (item) return item.title;
  if (note) return note;
  return taskTitle(state, thread);
}

/**
 * What runs on its own, grouped by the bot that runs it, the lead first. A timer or watch of an item
 * shows as the item, which is paused and resumed as one; the rest stand alone. `kept` names pages
 * that stopped following their sources while the owner was looking.
 */
export function plans(state: State, pages: readonly Page[], lead: string, kept: ReadonlySet<string> = new Set()): Plans {
  const done = runs(state);
  const ownerOf = (thread: string) => state.threads[thread]?.bot ?? lead;
  const lastIn = (thread: string, note?: string) => done.find((r) => r.thread === thread && (note === undefined || r.note === null || r.note === note)) ?? null;
  const all: Plan[] = [];

  for (const timer of Object.values(state.timers)) {
    if (timer.item !== null || timer.status !== "armed") continue;
    const note = typeof timer.input === "string" ? timer.input : undefined;
    all.push({ kind: "timer", key: `t${timer.id}`, bot: ownerOf(timer.thread), timer, last: lastIn(timer.thread, note) });
  }
  for (const watch of Object.values(state.watches)) {
    if (watch.item !== null || watch.status !== "active") continue;
    all.push({ kind: "watch", key: `w${watch.id}`, bot: ownerOf(watch.thread), watch, last: lastIn(watch.thread) });
  }
  const ended: Item[] = [];
  for (const item of Object.values(state.items)) {
    if (item.status === "done" || item.status === "dropped") {
      ended.push(item);
      continue;
    }
    const dues = [
      ...Object.values(state.timers).filter((t) => t.item === item.id && t.status === "armed").map((t) => t.due_at),
      ...Object.values(state.watches).flatMap((w) => (w.item === item.id && w.status === "active" && w.due !== null ? [w.due] : [])),
      ...reviews(state, item),
    ];
    const next = item.status === "open" && dues.length > 0 ? Math.min(...dues) : null;
    all.push({ kind: "item", key: `i${item.id}`, bot: item.bot || ownerOf(item.thread), item, next, last: lastIn(item.thread) });
  }
  for (const page of pages) {
    if (page.archived) continue;
    const routine = page.team?.routine ?? null;
    // A page switched off here stays listed until the owner leaves, so it can be switched on again.
    if (!routine && !page.watch && !("observer" in page) && !kept.has(page.id)) continue;
    all.push({ kind: "page", key: `p${page.id}`, bot: page.team?.lead ?? lead, page, routine });
  }

  const order = [lead, ...state.bots.map((b) => b.name).filter((n) => n !== lead)];
  const rank = (bot: string) => {
    const i = order.indexOf(bot);
    return i < 0 ? order.length : i;
  };
  const groups: Plans["groups"] = [];
  for (const plan of all.sort((a, b) => rank(a.bot) - rank(b.bot) || nextOf(a) - nextOf(b))) {
    const group = groups.at(-1);
    if (group && group.bot === plan.bot) group.plans.push(plan);
    else groups.push({ bot: plan.bot, plans: [plan] });
  }
  return { groups, ended: ended.sort((a, b) => b.updated_at - a.updated_at) };
}

/** When a plan runs next, for the order within a bot; unknown goes last. */
export function nextOf(plan: Plan): number {
  const at =
    plan.kind === "timer" ? plan.timer.due_at : plan.kind === "watch" ? plan.watch.due : plan.kind === "item" ? plan.next : (plan.routine?.due ?? plan.page.due ?? null);
  return typeof at === "number" ? at : Infinity;
}

/**
 * A five-field cron in words, as the owner reads the clock: the time of day comes from the next run,
 * so the cron's own zone (a leading CRON_TZ=, or UTC without one) never shows.
 */
export function cronText(cron: unknown, next: number): string | null {
  if (typeof cron !== "string") return null;
  const parts = cron.trim().replace(/^CRON_TZ=\S+\s+/, "").split(/\s+/);
  if (parts.length !== 5) return null;
  const [minute, hour, dom, month, dow] = parts as [string, string, string, string, string];
  // Every few minutes or hours has no time of day to say.
  if (!/^\d+$/.test(minute) || !/^\d+$/.test(hour)) return null;
  const at = new Date(next * 1000);
  const clock = `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
  if (month !== "*") return null;
  if (dom === "*" && dow === "*") return `每天 ${clock}`;
  if (dom === "*" && dow === "1-5") return `工作日 ${clock}`;
  if (dom === "*" && /^[0-7]$/.test(dow)) return `每${WEEKDAY[at.getDay()]} ${clock}`;
  if (/^\d+$/.test(dom) && dow === "*") return `每月 ${at.getDate()} 号 ${clock}`;
  return null;
}

/** A page routine's days and time in words; days count from Sunday = 0, as the clock tool sets them. */
export function routineText(r: Routine): string {
  const days = [...new Set(r.days ?? [])].sort((a, b) => a - b);
  if (days.length === 0 || !r.time) return r.name || "按助手自带的日程";
  if (days.length === 7) return `每天 ${r.time}`;
  if (days.join() === "1,2,3,4,5") return `工作日 ${r.time}`;
  return `每${days.map((d) => WEEKDAY[d] ?? "").join("、")} ${r.time}`;
}

const WEEKDAY = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

function firstLine(text: string): string {
  const line = text.split("\n").find((l) => l.trim()) ?? "";
  return line.trim();
}
