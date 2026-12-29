import { describe, expect, it } from "vitest";
import type { Check, Rule, Sample } from "../../views/Watch";
import { POST, numbersAfter } from "./watch";

const NEA = "https://api-open.data.gov.sg/v2/real-time/api/air-temperature";

function tryRule(more: Partial<Rule>): Check {
  const { stamp } = POST("/samples", { source: { type: "url", url: NEA } }) as Sample;
  return POST("/samples/check", { stamp, rule: { needle: "Changi", kind: "change", number: 0, threshold: "", ...more } }) as Check;
}

describe("numbersAfter", () => {
  it("skips station ids, clock times and dates, and drops thousands commas", () => {
    expect(numbersAfter("Changi (S24) · 28.4 deg C", "Changi")).toEqual(["28.4"]);
    expect(numbersAfter("共计 12:30 2026-12-17 收到 1,234 件", "共计")).toEqual(["1234"]);
    expect(numbersAfter("挂耳咖啡,3,4.2", "挂耳咖啡")).toEqual(["3", "4.2"]);
  });
});

describe("the demo preview", () => {
  it("reads the number on one line and compares it", () => {
    expect(tryRule({ kind: "gte", threshold: "30" }).result).toMatchObject({ state: "normal", value: "28.4", alert: false, edition: 1 });
    expect(tryRule({ kind: "lte", threshold: "29" }).result?.state).toBe("match");
  });

  it("refuses several lines and a blank threshold the way the server does", () => {
    expect(tryRule({ needle: "Road" }).error).toContain("有多行");
    expect(tryRule({ kind: "gte" }).error).toContain("十进制数");
  });

  it("lets a line that is not there yet be waited for", () => {
    expect(tryRule({ needle: "暴雨", kind: "appears" }).result?.state).toBe("missing");
  });

  it("refuses a stamp it never gave", () => {
    expect(() => POST("/samples/check", { stamp: "nope", rule: { needle: "x", kind: "change", number: 0, threshold: "" } })).toThrow("预览已过期");
  });
});
