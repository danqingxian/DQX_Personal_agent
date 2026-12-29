import type { Event } from "../api/types";
import { labelOf } from "../crew";
import { actionOf, safeText } from "./describe";

// Turns the event log of one Turn into the steps it took and what they cost. Pure, so it is tested without a page.

export interface Step {
  key: string;
  /** Unix seconds. */
  at: number;
  text: string;
  detail?: string;
  tone?: "wait" | "done" | "stop";
}

export interface Spent {
  /** Null for the bot that was asked; else the bot it handed work to. */
  bot: string | null;
  calls: number;
  input: number;
  cached: number;
  output: number;
  usd: number;
}

export interface Trace {
  steps: Step[];
  spent: Spent[];
  seconds: number;
  ended: boolean;
  /** Work handed out that was still going when this Turn ended: its cost is not in the sum. */
  open: string[];
  /** Some calls did not report what they used, so the sum is a lower bound. */
  partial: boolean;
}

const ENDS: Record<string, [string, NonNullable<Step["tone"]>]> = {
  "turn.succeeded": ["办完", "done"],
  "turn.failed": ["没答完", "stop"],
  "turn.cancelled": ["停下了", "stop"],
};
const ANSWERS: Record<string, string> = {
  approve: "你确认了",
  deny: "你没同意",
  happened: "你说已经办成了",
  did_not_happen: "你说没办成，再试一次",
  done: "你把浏览器交还了",
};

const num = (v: unknown) => (typeof v === "number" ? v : 0);
const str = (v: unknown) => (typeof v === "string" ? v : "");

/** `events` may hold other Turns' events in between; only this Turn and the ones it handed work to are read. */
export function readTrace(turn: string, events: Event[]): Trace {
  const steps: Step[] = [];
  const spent = new Map<string, Spent>();
  /** Turn id to the bot that runs it, for this Turn and everything below it. */
  const family = new Map<string, string | null>([[turn, null]]);
  const closed = new Set<string>();
  const calls = new Map<string, { step: Step; at: number }>();
  const asked = new Map<string, { step: Step; at: number; kind: string }>();
  let partial = false;
  let start = 0;
  let last = 0;

  for (const e of events) {
    const d = e.data;
    if (e.type === "delegation.started" && family.has(str(d.parent))) {
      family.set(str(d.child), str(d.to));
      continue;
    }
    if (e.turn === null || !family.has(e.turn) || closed.has(turn)) continue;
    if (e.type in ENDS) closed.add(e.turn);
    if (e.type === "model.called") {
      const bot = family.get(e.turn) ?? null;
      const sum = spent.get(bot ?? "") ?? { bot, calls: 0, input: 0, cached: 0, output: 0, usd: 0 };
      sum.calls += 1;
      sum.input += num(d.input_tokens);
      sum.cached += num(d.cache_read_input_tokens);
      sum.output += num(d.output_tokens);
      sum.usd += num(d.cost_usd);
      spent.set(bot ?? "", sum);
      if (d.usage_unknown) partial = true;
    }
    if (e.turn !== turn) continue;
    start ||= e.at;
    last = e.at;
    const add = (text: string, rest: Partial<Step> = {}): Step => {
      const step: Step = { key: `${e.id}`, at: e.at, text, ...rest };
      steps.push(step);
      return step;
    };
    switch (e.type) {
      case "turn.queued":
        add("收到");
        break;
      case "turn.started":
        if (num(d.run) > 1 && steps.at(-1)?.tone !== "wait" && interrupted(events, turn, e.id)) add("服务重启过，从断的地方接着办");
        break;
      case "context.compacted":
        add("把更早的对话整理成了摘要");
        break;
      case "context.recalled": {
        const ids = Array.isArray(d.ids) ? d.ids.length : 0;
        if (ids > 0) add(`想起 ${ids} 条记住的事`);
        break;
      }
      case "model.called":
        add(d.failed ? "想了一步，模型没答上来" : d.internal ? "整理要点" : "想了一步", {
          detail: d.usage_unknown ? "用量没报" : `${tokens(num(d.input_tokens) + num(d.output_tokens))} · ${usd(num(d.cost_usd))}`,
          ...(d.failed ? { tone: "stop" as const } : {}),
        });
        break;
      case "tool.requested": {
        const args = (d.arguments ?? {}) as Record<string, unknown>;
        const name = str(d.name);
        // The card that follows says the same.
        if (name === "hand_over") break;
        calls.set(str(d.execution_id), { at: e.at, step: add(name === "delegate" ? `派给 ${safeText(labelOf(str(args.to)))}` : actionOf(name)) });
        break;
      }
      case "tool.started": {
        const call = calls.get(str(d.execution_id));
        // Time spent waiting for a nod is not time the tool took.
        if (call) call.at = e.at;
        break;
      }
      case "tool.unknown": {
        const call = calls.get(str(d.execution_id));
        if (call) Object.assign(call.step, { detail: "结果不明", tone: "wait" });
        break;
      }
      case "tool.result": {
        const call = calls.get(str(d.execution_id));
        const result = d.result as { is_error?: boolean } | null;
        if (!call) break;
        if (d.state === "DENIED") Object.assign(call.step, { detail: "没做" });
        else if (d.state === "UNKNOWN") Object.assign(call.step, { detail: "结果不明", tone: "wait" });
        else if (result?.is_error) Object.assign(call.step, { detail: "没成", tone: "stop" });
        else call.step.detail = duration(e.at - call.at);
        break;
      }
      case "interaction.requested": {
        const kind = str(d.kind);
        if (kind === "delegation") break;
        const text = kind === "handoff" ? "请你接管浏览器" : kind === "reconcile" ? "请你核实结果" : "等你确认";
        asked.set(str(d.id), { at: e.at, kind, step: add(text, { tone: "wait" }) });
        break;
      }
      case "interaction.resolved": {
        const ask = asked.get(str(d.id));
        if (!ask) break;
        ask.step.detail = `等了 ${duration(e.at - ask.at)}`.replace("了 不", "了不");
        const answer = d.answer as { decision?: string } | undefined;
        add(d.expired ? "过期了，没做" : d.cancelled ? "取消了" : (ANSWERS[answer?.decision ?? ""] ?? "你答复了"));
        break;
      }
      case "signal.consumed":
        if (d.kind === "steer") add("看到你补的话");
        break;
      case "turn.limited":
        // The loop was stopped by a count, not by the model deciding it was finished.
        add(d.by === "usd" ? "到了这件事的花费上限，先交已有的结果" : d.by === "replies" ? "到了这件事的步数上限，先交已有的结果" : "同一步反复没有新结果，停下来先交代", { tone: "stop" });
        break;
      case "plan.updated":
        add("更新了计划");
        break;
      case "memory.changed":
        if (d.status === "active") add("记下一件事", { detail: safeText(str(d.text)).slice(0, 60) });
        break;
      default: {
        const end = ENDS[e.type];
        if (end) add(end[0], { tone: end[1] });
      }
    }
  }
  return {
    steps,
    spent: [...spent.values()],
    seconds: Math.max(0, last - start),
    ended: closed.has(turn),
    open: [...family].flatMap(([id, bot]) => (bot !== null && !closed.has(id) ? [bot] : [])),
    partial,
  };
}

/** A Turn also starts another run after each wait, which is not a restart. */
function interrupted(events: Event[], turn: string, before: number): boolean {
  const earlier = events.filter((e) => e.turn === turn && e.id < before);
  const mark = earlier.findLast((e) => e.type === "turn.waiting" || e.type === "run.interrupted" || e.type === "turn.started");
  return mark?.type !== "turn.waiting";
}

export function tokens(n: number): string {
  return n < 10_000 ? `${n} token` : `${(n / 10_000).toFixed(1)} 万 token`;
}

/** Small sums keep enough digits to say something. */
export function usd(n: number): string {
  if (n === 0) return "$0";
  if (n < 0.0001) return "不到 $0.0001";
  return `$${n.toFixed(n < 0.1 ? 4 : 2)}`;
}

export function duration(seconds: number): string {
  if (seconds < 1) return "不到 1 秒";
  if (seconds < 90) return `${Math.round(seconds)} 秒`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} 分钟`;
  return `${Math.round(seconds / 3600)} 小时`;
}
