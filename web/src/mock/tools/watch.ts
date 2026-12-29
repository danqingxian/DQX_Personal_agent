import { Rejected } from "../../api/errors";
import type { Check, Rule, Sample, WatchSource } from "../../views/Watch";

// 盯一行 in the demo: invented sources, and the rule tried the way dqx/app/pages/observer.py tries it.

/** Demo answers for this screen's page tools, keyed by the path after `/api`. */
export const GET: Record<string, unknown> = {};

const NEA = "https://api-open.data.gov.sg/v2/real-time/api/air-temperature";

const WEATHER = `新加坡环境局 NEA / data.gov.sg · 开放数据许可 https://data.gov.sg/open-data-licence
观测时间 2026-12-17T14:00:00+08:00 · 气温
Ang Mo Kio Avenue 5 (S109) · 30.6 deg C
Banyan Road (S117) · 31.2 deg C
Changi (S24) · 28.4 deg C
Clementi Road (S50) · 29.9 deg C
East Coast Parkway (S107) · 29.1 deg C
Pulau Ubin (S106) · 本次缺测
Woodlands Avenue 9 (S104) · 30.3 deg C`;

const SHOP = `松果文具 · 到货表
更新于 12 月 17 日 09:30
钢笔 F 尖 墨绿 · 缺货 · 168 元
钢笔 M 尖 深蓝 · 现货 4 支 · 168 元
A5 点阵本 · 现货 23 本 · 32 元
旅行手帐 内页替芯 · 下周到货
活动：满 200 减 20，到本月底`;

const SHEET = `名称,库存,单价
燕麦片,12,18.5
挂耳咖啡,3,4.2
洗衣液,1,39.9
纸巾,24,2.8`;

const LEDGER = `2026-12 人民币收入 12000.00 元，支出 2345.60 元
2026-11 人民币收入 12000.00 元，支出 4120.35 元
2026-12-16 餐饮美食 · 支出 38.00 元 午饭
2026-12-15 交通出行 · 支出 120.00 元 加油
2026-12-10 居家账单 · 支出 260.00 元 电费
2026-12-01 工资收入 · 收入 12000.00 元`;

function read(source: WatchSource): { name: string; text: string; url: string } {
  if (source.type === "url" && source.url === NEA) return { name: "新加坡气温 · NEA / data.gov.sg", text: WEATHER, url: NEA };
  if (source.type === "url") return { name: "松果文具 · 到货表", text: SHOP, url: source.url };
  if (source.type === "space") return { name: source.name || "家里的账", text: LEDGER, url: "" };
  return { name: "家里的存货.csv", text: SHEET, url: "" };
}

const samples = new Map<string, Sample>();

// Kept as written in observer.py: clock times, dates, station ids (S24) and cell names (B12) are not numbers.
const TOKEN = /(?<![a-zA-Z0-9.:/+-])[-+]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?![0-9.:/-]|[eE][0-9+-])/g;
const LIMIT = /^[-+]?[0-9]{1,15}(?:\.[0-9]{1,10})?$/;

/** The numbers to the right of the needle on its line, commas dropped. */
export function numbersAfter(line: string, needle: string): string[] {
  const at = line.indexOf(needle);
  if (at < 0) return [];
  return [...line.slice(at + needle.length).matchAll(TOKEN)].map((m) => m[0].replace(/,/g, "")).slice(0, 100);
}

/** The first reading of a rule, refused the way the server refuses it. */
export function preview(text: string, rule: Rule, at: number): Check {
  const hits = text
    .split(/\r?\n/)
    .filter((l) => l.includes(rule.needle))
    .map((l) => l.trim());
  const line = hits[0] ?? "";
  const numbers = numbersAfter(line, rule.needle);
  const found = { line: line.slice(0, 720), count: hits.length, numbers, error: "", result: null };
  const refuse = (error: string): Check => ({ ...found, error });
  let state: "normal" | "match" | "missing" = "normal";
  let value: string | null = null;
  if (hits.length === 0) {
    if (rule.kind !== "appears") return refuse("没找到这一行，换几个原文里的字试试。");
    state = "missing";
  } else if (rule.kind === "appears") {
    state = "match";
  } else if (hits.length > 1) {
    return refuse("有多行包含这些字。再多选几个字，直到只剩一行。");
  } else if (line.length > 720) {
    return refuse("这一行超过 720 字，换一份按行排好的资料。");
  } else if (rule.kind !== "change") {
    value = numbers[rule.number] ?? null;
    if (value === null) return refuse("没找到这个数。把关键词留在数字左边，避开日期、时间和编号。");
    if (!LIMIT.test(value) || !LIMIT.test(rule.threshold)) return refuse("请选择读数，填入一个十进制数，不带单位。");
    const [v, t] = [Number(value), Number(rule.threshold)];
    if (rule.kind === "lte" ? v <= t : v >= t) state = "match";
  }
  const headline =
    state === "missing" ? "还没出现" : rule.kind === "appears" ? `已出现 · ${line.slice(0, 90)}` : rule.kind === "change" ? line.slice(0, 120) : `${value}${state === "match" ? " · 已符合条件" : ""}`;
  return { ...found, result: { at, line, state, value, alert: false, headline, edition: 1 } };
}

/** Demo writes. Return undefined for a path this screen does not own. */
export function POST(path: string, body: unknown): unknown {
  if (path === "/samples") {
    const { source } = body as { source: WatchSource };
    const sample: Sample = { stamp: crypto.randomUUID(), at: Date.now() / 1000, truncated: false, ...read(source) };
    samples.set(sample.stamp, sample);
    return sample;
  }
  if (path === "/samples/check") {
    const { stamp, rule } = body as { stamp: string; rule: Rule };
    const sample = samples.get(stamp);
    if (!sample) throw new Rejected(422, { code: "invalid_request", message: "预览已过期，请重新读取。" });
    return preview(sample.text, rule, sample.at);
  }
  return undefined;
}
