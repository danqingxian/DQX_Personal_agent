import { labelOf } from "../crew";

// Turns a tool call into words a person can check before saying yes. Pure, so it is tested without a page.

/** What each known tool does, in the owner's words. Unknown tools are shown by their real name. */
const ACTIONS: Record<string, string> = {
  mail_send: "发送邮件",
  mail_draft: "起草邮件",
  mail_read: "读取邮件",
  mail_search: "搜索邮件",
  fetch_url: "读取公开数据",
  web_search: "搜索网页",
  browser_open: "用浏览器打开网页",
  watch_add: "开始盯着一个来源",
  timer_set: "设一个提醒",
  item_open: "新开一件事项",
  item_update: "更新事项",
  item_close: "结束事项",
  memory_write: "记住一件事",
  mail_save_draft: "保存邮件草稿（不会发送）",
  follow_up: "跟进一件事",
  remember: "记住一件事",
  rank_jobs: "给职位排序",
  track_reply: "等一封回信",
  revise_reply: "调整等回信的事项",
  send_email: "发送邮件",
  calendar_list: "看日历",
  calendar_create: "加进日历",
  calendar_update: "改日历上的安排",
  calendar_delete: "删掉日历上的安排",
  delegate: "派给别的 bot",
  schedule: "设一个定期任务",
  recall: "翻记忆",
  forget: "忘掉一件事",
  load_skill: "看做法",
  read_file: "读文件",
  write_file: "写文件",
  browser_read: "看网页内容",
  browser_click: "点网页上的东西",
  browser_type: "在网页上打字",
  browser_select: "在网页上选一项",
  browser_steps: "在网页上连着做几步",
  browser_scroll: "翻网页",
  mac_open: "打开 Mac 应用",
  mac_choose_text: "在 Mac 上选择文本文件并分享给 DQX",
  pc_open: "在 Windows 电脑上打开",
  pc_choose_text: "在 Windows 电脑上选择文本文件并分享给 DQX",
  plan_set: "排计划",
  step_done: "核对一步做完没有",
  cloud_desktop: "操作云电脑",
  browser_screenshot: "给网页截图",
  hand_over: "请你接管浏览器",
  shell: "运行命令",
  python: "运行代码",
};

const WEEKDAY = ["日", "一", "二", "三", "四", "五", "六"];

export interface Deadline {
  /** "2026年12月18日 周五 15:00" in the offset the ISO text carries. */
  wall: string;
  /** "UTC+08:00" */
  offset: string;
  /** 1 (Monday) to 7 (Sunday) of the date as written. */
  weekday: number;
  /** The same instant on this device's clock, with weekday and zone, when that differs from `wall`. */
  local: string | null;
  at: number;
}

/** Offset in minutes east of UTC, as a label like "UTC+08:00". */
export function offsetLabel(minutes: number): string {
  const sign = minutes < 0 ? "-" : "+";
  const m = Math.abs(minutes);
  return `UTC${sign}${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
}

/** This device's zone name, such as Asia/Shanghai. */
export function deviceZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || "本机时区";
}

/**
 * Reads an ISO time that carries an offset (the contract's `deadline`) and says
 * which day it is: the date, weekday and zone as written, never guessed from
 * this device. Null when the text is not such a time.
 */
export function readDeadline(iso: unknown): Deadline | null {
  if (typeof iso !== "string") return null;
  const m = /^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)(?::(\d\d)(?:\.\d+)?)?(Z|[+-]\d\d:?\d\d)$/.exec(iso.trim());
  if (!m) return null;
  const [, y, mo, d, h, mi, , zone] = m;
  let minutes = 0;
  if (zone && zone !== "Z") {
    const z = /([+-])(\d\d):?(\d\d)/.exec(zone);
    if (z) minutes = (z[1] === "-" ? -1 : 1) * (Number(z[2]) * 60 + Number(z[3]));
  }
  const at = Date.parse(iso.trim().replace(" ", "T"));
  if (Number.isNaN(at)) return null;
  const day = new Date(Date.UTC(Number(y), Number(mo) - 1, Number(d)));
  const dow = day.getUTCDay();
  const offset = offsetLabel(minutes);
  const wall = `${y}年${Number(mo)}月${Number(d)}日 周${WEEKDAY[dow]} ${h}:${mi}`;
  const here = new Date(at);
  const localOffset = -here.getTimezoneOffset();
  const local =
    localOffset === minutes
      ? null
      : `${here.getFullYear()}年${here.getMonth() + 1}月${here.getDate()}日 周${WEEKDAY[here.getDay()]} ${String(here.getHours()).padStart(2, "0")}:${String(here.getMinutes()).padStart(2, "0")}（${deviceZone()}，${offsetLabel(localOffset)}）`;
  return { wall, offset, weekday: dow === 0 ? 7 : dow, local, at: at / 1000 };
}

/** "周三" for the contract's weekday number (Monday 1, Sunday 7). */
export function weekdayName(n: unknown): string | null {
  return typeof n === "number" && Number.isInteger(n) && n >= 1 && n <= 7 ? `周${WEEKDAY[n % 7]}` : null;
}

/** A `datetime-local` value ("2026-12-18T15:00") read on this device's clock, as ISO text with this device's offset. */
export function localToIso(value: string): string | null {
  const m = /^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)$/.exec(value);
  if (!m) return null;
  const date = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]));
  if (Number.isNaN(date.getTime()) || date.getMonth() !== Number(m[2]) - 1) return null;
  const off = -date.getTimezoneOffset();
  const abs = Math.abs(off);
  return `${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:00${off < 0 ? "-" : "+"}${String(Math.floor(abs / 60)).padStart(2, "0")}:${String(abs % 60).padStart(2, "0")}`;
}

/** An instant as a `datetime-local` value on this device's clock. */
export function isoToLocalInput(iso: unknown): string {
  const d = readDeadline(iso);
  if (!d) return "";
  const t = new Date(d.at * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${t.getFullYear()}-${p(t.getMonth() + 1)}-${p(t.getDate())}T${p(t.getHours())}:${p(t.getMinutes())}`;
}

/** How often a check runs, from seconds. */
export function everyText(seconds: unknown): string | null {
  if (typeof seconds !== "number" || !(seconds > 0)) return null;
  if (seconds < 90) return `每 ${Math.round(seconds)} 秒`;
  if (seconds < 5400) return `每 ${Math.round(seconds / 60)} 分钟`;
  if (seconds < 172800) return `每 ${Math.round(seconds / 3600)} 小时`;
  return `每 ${Math.round(seconds / 86400)} 天`;
}

export interface ReplyProgressText {
  lines: string[];
  /** The check could not run: nothing may be said about whether mail came. */
  blocked: boolean;
}

/** What a mail watch's progress says, in words that do not claim more than it knows. */
export function progressText(p: { checked: number; matches?: number; pending: number; more: boolean; through: number | null; problem: string | null } | null | undefined): ReplyProgressText {
  if (!p) return { lines: ["还没有检查结果。"], blocked: false };
  const lines = [`已判断 ${p.checked} 封新邮件${typeof p.matches === "number" ? `，其中 ${p.matches} 封符合条件` : ""}`];
  if (p.pending > 0) lines.push(`本页还有 ${p.pending} 封没判断完或要重试`);
  if (p.more) lines.push("还有后面的邮件，或正在补查");
  lines.push(p.through === null ? "还没有完整查完过一次" : `最近一次完整检查取样于 ${formatTime(p.through)}`);
  if (p.problem) lines.push(`检查受阻：${safeText(p.problem)}。这不代表没有来信，还在待核实。`);
  return { lines, blocked: p.problem !== null && p.problem !== "" };
}

export interface ReplyPlan {
  title: string;
  prompt: string;
  deadline: Deadline | null;
  deadlineRaw: string;
  weekday: string | null;
  /** The weekday asked for does not match the date written. */
  weekdayClash: boolean;
  every: string | null;
  draft: { to: string; subject: string; body: string } | null;
  /** Some but not all of the draft's three parts were given. */
  draftPartial: boolean;
}

/** How a reply watch stops (contract 9.1 `mode`), in plain words. Missing means first. */
export function modeText(mode: unknown): string {
  if (mode === undefined || mode === null || mode === "" || mode === "first") return "看到第一封符合的新邮件就通知你，然后结束，不再等后面的信";
  if (mode === "each") return "每来一封符合的新邮件都单独通知你，一直检查到截止时间";
  return `未知的停止方式「${safeText(String(mode))}」，请拒绝后让 DQX 改成“首封即止”或“逐封通知”`;
}

/** Where notices land: written into the DQX page only, never pushed. */
export const NOTICE_LIMIT = "提醒只写进 DQX 网页的“今天”，不会推送到手机或邮箱。关掉网页后后台仍会查信，但要下次打开 DQX 才看得到。";

/** What a plain watch_add asks for: condition, how often, from where. */
export function watchPlan(args: Record<string, unknown>): { kind: string; prompt: string; every: string; source: string } {
  const kinds: Record<string, string> = { mail: "新邮件", page: "网页变化", mcp: "只读查询结果" };
  const k = str(args.kind);
  const params = args.arguments && typeof args.arguments === "object" ? JSON.stringify(args.arguments) : "";
  const source = [str(args.url), str(args.tool), params].filter(Boolean).join(" · ");
  return {
    kind: kinds[k] ?? (k ? `未知类型 ${safeText(k)}` : "（没写类型）"),
    prompt: safeText(str(args.prompt)),
    every: everyText(args.every_s ?? 300) ?? "（频率无效）",
    source: safeText(source) || (k === "mail" ? "收件箱" : "（没写来源）"),
  };
}

const str = (v: unknown): string => (typeof v === "string" ? v : "");

/** The plan inside a track_reply call, so the owner reads dates and the whole draft instead of raw arguments. */
export function replyPlan(args: Record<string, unknown>): ReplyPlan {
  const deadline = readDeadline(args.deadline);
  const given = [args.draft_to, args.draft_subject, args.draft_body].filter((v) => v !== undefined && v !== null && v !== "").length;
  const wd = typeof args.weekday === "number" ? args.weekday : null;
  return {
    title: safeText(str(args.title)),
    prompt: safeText(str(args.prompt)),
    deadline,
    deadlineRaw: safeText(str(args.deadline)),
    weekday: weekdayName(args.weekday),
    weekdayClash: deadline !== null && wd !== null && wd !== deadline.weekday,
    every: everyText(args.every_s),
    draft: given === 3 ? { to: safeText(str(args.draft_to)), subject: safeText(str(args.draft_subject)), body: safeText(str(args.draft_body)) } : null,
    draftPartial: given > 0 && given < 3,
  };
}

export function actionOf(name: string): string {
  return ACTIONS[name] ?? `运行工具 ${name}`;
}

/** The question on an approval card. It names the address or title in the call itself, never a guess at who that is. */
export function askOf(name: string, args: Record<string, unknown>): string {
  const pick = (key: string) => (typeof args[key] === "string" && args[key] ? safeText(args[key] as string) : "");
  if (name === "cloud_desktop" && args.action === "confirm_click") return "允许在当前窗口点击吗？";
  if (name === "cloud_desktop" && args.action === "double_click") return "允许在当前窗口双击吗？";
  if (name === "cloud_desktop" && args.action === "typing") return "把下面的内容输入当前窗口？";
  if (name === "cloud_desktop" && (args.action === "press" || args.action === "hotkey")) return `在当前窗口按下「${pick("key") || pick("keys")}」？`;
  if (name === "cloud_desktop" && args.action === "present") return "在云电脑上生成并打开这份文档？";
  if (name === "cloud_desktop" && args.action === "open_url") return "用云电脑打开这个网页？";
  if (name === "mail_send" || name === "send_email") return pick("to") ? `把邮件发给 ${pick("to")}？` : "把这封邮件发出去？";
  if (name === "calendar_create") return pick("title") ? `把「${pick("title")}」加进日历？` : "加进日历？";
  if (name === "delegate") return `让 ${labelOf(pick("to"))} 去办？`;
  return `${actionOf(name)}？`;
}

/** Words for yes and no that say what will happen. */
export function choicesOf(name: string): { yes: string; no: string } {
  if (name === "mail_send" || name === "send_email") return { yes: "OK，发出去", no: "不发" };
  if (name === "calendar_create") return { yes: "OK，加上", no: "不加" };
  if (name === "calendar_delete") return { yes: "OK，删掉", no: "不删" };
  return { yes: "OK，去做", no: "不做" };
}

export interface Field {
  label: string;
  value: string;
  /** Long or multi-line: shown in its own scrolling box. */
  long: boolean;
}

const LABELS: [RegExp, string][] = [
  [/^(to|recipient|recipients)$/, "收件人"],
  [/^cc$/, "抄送"],
  [/^subject$/, "主题"],
  [/^(body|text|content|message)$/, "正文"],
  [/^(url|uri|link)$/, "网址"],
  [/^(query|q|keyword)$/, "搜索词"],
  [/^(id|message_id)$/, "对象"],
  [/^(title|name)$/, "标题"],
  [/^(at|time|when|due|due_at|run_at|schedule|every|interval|delay)$/, "时间"],
  [/^(source)$/, "来源"],
  [/^交给$/, "交给"],
  [/^交代的事$/, "交代的事"],
  [/^之后$/, "之后"],
];

const PRIMARY_ORDER = ["收件人", "抄送", "主题", "正文", "网址", "搜索词", "对象", "标题", "时间", "来源", "交给", "交代的事", "之后"];

/** Characters that change how text reads without being seen: direction overrides, zero-width marks, controls. */
// eslint-disable-next-line no-control-regex, no-irregular-whitespace
const HIDDEN = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f​-‏‪-‮⁠-⁤⁦-⁩﻿]/g;

/** Makes hidden characters visible, so a subject cannot flip or disguise what is around it. */
export function safeText(text: string): string {
  return text.replace(HIDDEN, (c) => `⟦U+${c.charCodeAt(0).toString(16).toUpperCase().padStart(4, "0")}⟧`);
}

export function formatValue(key: string, value: unknown): string {
  if (typeof value === "string") return safeText(value);
  if (typeof value === "number" && /(^|_)(at|time|due)$/.test(key) && value > 1e9) return formatTime(value);
  if (value === null || typeof value !== "object") return String(value);
  return safeText(JSON.stringify(value, null, 2));
}

export function formatTime(seconds: number): string {
  return new Date(seconds * 1000).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

/**
 * Splits a call's arguments into what the owner needs to see (recipient,
 * subject, the whole body, address, time, source) and the rest, which a
 * disclosure holds. A tool this page does not know shows every argument, and
 * one that sends something shows all of it: nothing is cut off.
 */
export function describeArgs(args: Record<string, unknown>): { primary: Field[]; other: Field[] } {
  const primary: Field[] = [];
  const other: Field[] = [];
  const used = new Set<string>();
  for (const [key, value] of Object.entries(args)) {
    const label = LABELS.find(([pattern]) => pattern.test(key))?.[1];
    const text = formatValue(key, value);
    const field = { label: label && !used.has(label) ? label : key, value: text, long: text.includes("\n") || text.length > 60 };
    if (label && !used.has(label)) {
      used.add(label);
      primary.push(field);
    } else other.push(field);
  }
  primary.sort((a, b) => PRIMARY_ORDER.indexOf(a.label) - PRIMARY_ORDER.indexOf(b.label));
  return { primary, other };
}

/** The host of a URL, to show it apart: the part of an address people check. Null when the text is no URL. */
export function hostOf(url: string): string | null {
  try {
    return new URL(url).host;
  } catch {
    return null;
  }
}

/** A short phrase for where an item or notification came from. */
export function sourceLabel(source: unknown): string {
  if (typeof source === "string") return safeText(source);
  if (source && typeof source === "object") {
    const s = source as Record<string, unknown>;
    const kind = typeof s.kind === "string" ? s.kind : typeof s.type === "string" ? s.type : "";
    const detail = ["query", "url", "sender", "from", "name"].map((k) => s[k]).find((v) => typeof v === "string");
    return safeText([kind, detail].filter(Boolean).join(" · ")) || "外部来源";
  }
  return "";
}

/** Why the owner is asked, from the contract's `policy`. */
export function whyAsked(policy: "always" | "tainted" | undefined, kind: string): string {
  if (kind === "reconcile") return "上一次尝试没有留下结果，动作可能已经发生了，我不能替你猜。";
  if (policy === "tainted") return "这段对话读过外部内容（网页或邮件），平时不用问的动作这次也要你点头。";
  if (policy === "always") return "这个动作每次都要你批准。";
  return "这个动作需要你确认。";
}

/** "还剩 3 分钟" style, from the deadline and the current time, both in seconds. */
export function remaining(deadline: number | null, now: number): { text: string; over: boolean } | null {
  if (deadline === null) return null;
  const left = Math.round(deadline - now);
  if (left <= 0) return { text: "已过期，没有做", over: true };
  if (left < 90) return { text: `还剩 ${left} 秒，过期就不做了`, over: false };
  if (left < 5400) return { text: `还剩 ${Math.round(left / 60)} 分钟，过期就不做了`, over: false };
  return { text: `还剩 ${Math.round(left / 3600)} 小时，过期就不做了`, over: false };
}

/** The most recently judged mails (at most five), tolerating old or malformed snapshots. Subjects are external text. */
export function readRecent(v: unknown): { id: string; subject: string; relevant: boolean }[] {
  if (!Array.isArray(v)) return [];
  const out: { id: string; subject: string; relevant: boolean }[] = [];
  for (const m of v) {
    if (!m || typeof m !== "object") continue;
    const r = m as Record<string, unknown>;
    if (typeof r.id !== "string" || typeof r.relevant !== "boolean") continue;
    out.push({ id: r.id, subject: typeof r.subject === "string" ? r.subject : "", relevant: r.relevant });
  }
  return out.slice(0, 5);
}

/** What a timer reminds of, from its input, without showing the object itself. */
export function timerWhat(input: unknown): string {
  if (typeof input === "string") return safeText(input);
  if (input && typeof input === "object") {
    const o = input as Record<string, unknown>;
    const v = ["prompt", "text", "message", "note", "input", "title"].map((k) => o[k]).find((x) => typeof x === "string" && x !== "");
    if (typeof v === "string") return safeText(v);
  }
  return "";
}
