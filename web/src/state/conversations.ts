import type { Interaction } from "../api/types";
import { labelOf, toLabels } from "../crew";
import { actionOf, askOf } from "./describe";
import type { Marks } from "./read";
import { GROUP, type State } from "./reducer";
import { activity, answerable, firstLine, textOf, type Activity } from "./selectors";

/** A chat in 消息: the main bot's, a helper's own, or the group. */
export interface Conversation {
  /** The thread it is kept under; the group's is GROUP. */
  key: string;
  /** Null for the group. */
  bot: string | null;
  name: string;
  preview: string;
  /** When the last message was said, in seconds; null when nothing has been. */
  at: number | null;
  /** The last message id in it, for the order of the list. */
  last: number;
  unread: number;
  /** Cards in it that wait for the owner. */
  asks: Interaction[];
  doing: Activity;
}

export type Filter = "all" | "asks" | "unread";

const DM = "dm-";

/** The main bot talks in `main`; every other bot has a thread of its own with the owner. */
export function dmOf(bot: string, lead: string): string {
  return bot === lead ? "main" : `${DM}${bot}`;
}

export function botOfDm(thread: string): string | null {
  return thread.startsWith(DM) && thread.length > DM.length ? thread.slice(DM.length) : null;
}

export function leadOf(state: State): string {
  return state.threads.main?.bot ?? "dqx";
}

/** A bot's chat, and the threads whose results go into it: its items, timers and work handed to it. */
export function threadsOf(state: State, bot: string, lead: string): string[] {
  const own = dmOf(bot, lead);
  const more = Object.values(state.threads)
    .filter((t) => t.bot === bot && t.kind !== "member" && t.id !== own && t.id !== "main")
    .map((t) => t.id);
  return [own, ...more];
}

function memberThreads(state: State): Set<string> {
  return new Set(Object.values(state.threads).filter((t) => t.kind === "member").map((t) => t.id));
}

/** The threads a chat reads from: a bot's, or every group member's. */
export function threadsOfKey(state: State, key: string): string[] {
  if (key === GROUP) return [...memberThreads(state)];
  const lead = leadOf(state);
  return threadsOf(state, key === "main" ? lead : (botOfDm(key) ?? lead), lead);
}

/** The newest message id in a chat; the group counts its lines instead. */
export function lastIdOf(state: State, key: string): number {
  if (key === GROUP) return state.timeline.length;
  const threads = new Set(threadsOfKey(state, key));
  let last = 0;
  for (const m of state.messages) if (threads.has(m.thread) && m.id > last) last = m.id;
  return last;
}

/** Cards that wait for the owner in one chat of 消息. */
export function asksOf(state: State, key: string): Interaction[] {
  return asksIn(state, new Set(threadsOfKey(state, key)));
}

function asksIn(state: State, threads: Set<string>): Interaction[] {
  return Object.values(state.interactions)
    .filter((c) => answerable(c) && threads.has(state.turns[c.turn]?.thread ?? ""))
    .sort((a, b) => (a.deadline ?? Infinity) - (b.deadline ?? Infinity));
}

function doingIn(state: State, threads: string[]): Activity {
  const each = threads.map((t) => activity(state, t));
  return each.includes("waiting") ? "waiting" : each.includes("working") ? "working" : "idle";
}

function botChat(state: State, bot: string, lead: string, marks: Marks): Conversation {
  const key = dmOf(bot, lead);
  const threads = threadsOf(state, bot, lead);
  const inChat = new Set(threads);
  const mark = marks[key];
  let preview = "";
  let at: number | null = null;
  let last = 0;
  let unread = 0;
  for (const m of state.messages) {
    if (!inChat.has(m.thread)) continue;
    last = Math.max(last, m.id);
    const text = textOf(m.content);
    // What a timer or another bot told this one is its instruction, not part of the conversation.
    if (!text || (m.role === "user" && m.origin !== "owner" && m.origin !== null)) continue;
    preview = firstLine(text);
    at = state.said[m.id] ?? at;
    if (m.role === "assistant" && mark !== undefined && m.id > mark) unread++;
  }
  for (const o of state.outgoing) if (o.thread === key) preview = firstLine(o.text);
  return { key, bot, name: labelOf(bot), preview, at, last, unread, asks: asksIn(state, inChat), doing: doingIn(state, threads) };
}

function groupChat(state: State, marks: Marks): Conversation {
  const members = memberThreads(state);
  const names = state.bots.map((b) => b.name);
  const said = state.timeline.findLast((m) => m.text);
  const mark = marks[GROUP];
  let last = 0;
  let at: number | null = null;
  for (const m of state.messages) {
    if (!members.has(m.thread)) continue;
    last = Math.max(last, m.id);
    at = state.said[m.id] ?? at;
  }
  const unread = mark === undefined ? 0 : state.timeline.slice(mark).filter((m) => m.speaker !== "owner").length;
  const preview = !state.group
    ? "拉几个 bot 一起商量"
    : said
      ? `${said.speaker === "owner" ? "你" : labelOf(said.speaker)}：${firstLine(toLabels(said.text, names))}`
      : "还没人说话";
  return { key: GROUP, bot: null, name: "群聊", preview, at, last, unread, asks: asksIn(state, members), doing: doingIn(state, [...members]) };
}

/** 消息's list: the main bot first, then each helper and the group by their latest message. */
export function conversations(state: State, marks: Marks): Conversation[] {
  const lead = leadOf(state);
  const helpers = state.bots.filter((b) => b.name !== lead).map((b) => botChat(state, b.name, lead, marks));
  const rest = state.bots.length > 1 ? [...helpers, groupChat(state, marks)] : helpers;
  rest.sort((a, b) => b.last - a.last);
  return [botChat(state, lead, lead, marks), ...rest];
}

export function filtered(list: Conversation[], filter: Filter): Conversation[] {
  if (filter === "asks") return list.filter((c) => c.asks.length > 0);
  if (filter === "unread") return list.filter((c) => c.unread > 0);
  return list;
}

/** A time short enough for a list row: the hour today, 昨天, the weekday this week, else the date. */
export function shortTime(seconds: number, now: number): string {
  const d = new Date(seconds * 1000);
  const today = new Date(now * 1000);
  const day = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((day(today) - day(d)) / 86_400_000);
  if (days <= 0) return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  if (days === 1) return "昨天";
  if (days < 7) return `周${"日一二三四五六"[d.getDay()]}`;
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

/** A card's question on one line, for a row in the list. */
export function askLine(card: Interaction): string {
  const { name, arguments: args = {} } = card.prompt;
  if (card.kind === "approval") return askOf(name, args);
  if (card.kind === "reconcile") return `${actionOf(name)}，办成了没有？`;
  if (card.kind === "handoff") return "请你接管浏览器";
  return actionOf(name);
}
