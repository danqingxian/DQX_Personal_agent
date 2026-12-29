import type { Bot, Timer, Watch } from "../api/types";
import ASKS from "../asks.json";
import { readPersona } from "../crew";
import type { State } from "./reducer";

/** The plugins as 插件 names them, the tools that use each, and what they let a helper do. */
export const PLUGINS: [string, RegExp, string][] = [
  ["邮箱", /^(mail_|send_email$|track_reply$|revise_reply$)/, "搜信、读信、存草稿、发信、等回信"],
  ["日历", /^calendar_/, "看日程、加日程"],
  ["网页", /^fetch_url$/, "打开网址读内容"],
  ["浏览器", /^(browser_|hand_over$)/, "在网页上点和填，你随时能接手"],
];

/** Which plugins a bot can use. Memory, files and the like are every bot's own and are not plugins. */
export function pluginsOf(tools: string[]): string[] {
  return PLUGINS.filter(([, re]) => tools.some((t) => re.test(t))).map(([name]) => name);
}

/**
 * What a bot always asks the owner before doing, from the gate's own table (asks.json, checked against
 * dqx/harness/policy.py by tests/test_asks_table.py). Empty when it holds none of those tools.
 */
export function confirmsOf(tools: string[]): string {
  const table = ASKS as Record<string, string>;
  const said = [...new Set(tools.flatMap((t) => (table[t] ? [table[t]] : [])))];
  return said.length > 0 ? `${said.join("、")}之前` : "";
}

/** What the owner wrote about how a bot works. The ones that come with DQX have only an English prompt, which is not shown. */
export function briefOf(bot: Bot): string {
  return readPersona(bot.persona)?.how.trim() ?? "";
}

/** A bot's live timers and watches: those that wake one of its threads. A thread nobody claimed is the main bot's. */
export function wakesOf(state: State, bot: string, lead: string): { timers: Timer[]; watches: Watch[] } {
  const owner = (thread: string) => state.threads[thread]?.bot ?? lead;
  return {
    timers: Object.values(state.timers).filter((t) => t.status === "armed" && owner(t.thread) === bot),
    watches: Object.values(state.watches).filter((w) => w.status === "active" && owner(w.thread) === bot),
  };
}
