import { describe, expect, it } from "vitest";
import { canStart, linesOf, pickNeedle, readout, ruleSentence, suggestTitle, verdict, type Check, type Rule } from "./Watch";

const rule = (more: Partial<Rule> = {}): Rule => ({ needle: "Changi", kind: "change", number: 0, threshold: "", ...more });
const check = (more: Partial<Check> = {}): Check => ({
  line: "Changi (S24) · 28.4 deg C",
  numbers: ["28.4"],
  count: 1,
  error: "",
  result: { at: 1, line: "Changi (S24) · 28.4 deg C", state: "normal", value: null, alert: false, headline: "", edition: 1 },
  ...more,
});

describe("pickNeedle", () => {
  const weather = linesOf("观测时间 2026-12-17T14:00:00+08:00 · 气温\nAng Mo Kio Avenue 5 (S109) · 30.6 deg C\nChangi (S24) · 28.4 deg C");
  const ledger = linesOf("2026-12 人民币收入 12000.00 元，支出 2345.60 元\n2026-11 人民币收入 12000.00 元，支出 4120.35 元\n2026-12-16 餐饮美食 · 支出 38.00 元 午饭");

  it("takes a word no other line has", () => {
    expect(pickNeedle("Changi (S24) · 28.4 deg C", weather)).toBe("Changi");
  });

  it("falls back to the shortest start no other line has, so the numbers stay on its right", () => {
    expect(pickNeedle(ledger[0] ?? "", ledger)).toBe("2026-12 人民币收入");
  });

  it("ends with the line's start when nothing is unique", () => {
    expect(pickNeedle("同一行", ["同一行", "同一行"])).toBe("同一行");
  });
});

describe("verdict", () => {
  it("asks for words before anything else", () => {
    expect(verdict(rule({ needle: "" }), null, "")?.tone).toBe("wait");
  });

  it("says the server's refusal", () => {
    expect(verdict(rule(), null, "预览已过期，请重新读取。")).toEqual({ tone: "warn", text: "预览已过期，请重新读取。" });
  });

  it("names the words when no line has them", () => {
    expect(verdict(rule({ needle: "Tuas" }), check({ count: 0, error: "x", result: null }), "")?.text).toContain("「Tuas」");
  });

  it("is fine with no line yet when waiting for one to appear", () => {
    expect(verdict(rule({ kind: "appears" }), check({ count: 0, result: { ...check().result!, state: "missing" } }), "")?.tone).toBe("ok");
  });

  it("asks for one line when several match", () => {
    expect(verdict(rule(), check({ count: 3, error: "x", result: null }), "")?.text).toContain("有 3 行");
  });

  it("asks for a threshold before showing the server's words for a blank one", () => {
    const blank = check({ error: "请选择读数，填入一个十进制数，不带单位。", result: null });
    expect(verdict(rule({ kind: "gte" }), blank, "")).toEqual({ tone: "wait", text: "填一个数，到了就提醒你。" });
  });

  it("says an already matching line is only a starting point", () => {
    const met = check({ result: { ...check().result!, state: "match", value: "28.4" } });
    expect(verdict(rule({ kind: "lte", threshold: "30" }), met, "")?.text).toContain("先记作起点");
  });
});

describe("canStart", () => {
  it("needs one clean line and a number for a numeric rule", () => {
    expect(canStart(rule(), check())).toBe(true);
    expect(canStart(rule(), check({ count: 2 }))).toBe(false);
    expect(canStart(rule(), check({ error: "x" }))).toBe(false);
    expect(canStart(rule({ kind: "gte", threshold: "30 度" }), check())).toBe(false);
    expect(canStart(rule({ kind: "gte", threshold: "30" }), check())).toBe(true);
  });
});

describe("readout", () => {
  it("shows the chosen number, the line, or how many lines are there", () => {
    expect(readout(rule({ kind: "gte", number: 1 }), check({ numbers: ["3", "4.2"] }))).toEqual({ size: "num", text: "4.2" });
    expect(readout(rule(), check())?.size).toBe("line");
    expect(readout(rule({ kind: "appears" }), check({ count: 2 }))).toEqual({ size: "word", text: "有 2 行" });
    expect(readout(rule(), check({ count: 2 }))).toBeNull();
  });
});

describe("words for a rule", () => {
  it("names the number and the direction", () => {
    expect(suggestTitle(rule({ kind: "gte", threshold: "30" }))).toBe("Changi 到 30 以上");
    expect(ruleSentence(rule({ kind: "lte", number: 1, threshold: "2" }))).toBe("「Changi」后面第 2 个数到 2 或以下时提醒");
  });
});
