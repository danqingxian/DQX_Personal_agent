import { describe, expect, it } from "vitest";
import { modeText, progressText, watchPlan } from "./describe";

describe("reply mode and plain watches", () => {
  it("defaults to stopping at the first match and spells out each", () => {
    expect(modeText(undefined)).toContain("第一封");
    expect(modeText("first")).toContain("结束");
    expect(modeText("each")).toContain("每来一封");
    expect(modeText("each")).toContain("截止");
    expect(modeText("weird")).toContain("未知");
  });

  it("counts matches separately from checked mail", () => {
    const t = progressText({ checked: 5, matches: 2, pending: 0, more: false, through: null, problem: null });
    expect(t.lines[0]).toBe("已判断 5 封新邮件，其中 2 封符合条件");
  });

  it("reads a watch_add as condition, frequency and source instead of raw JSON", () => {
    const w = watchPlan({ kind: "mcp", prompt: "有新面试", every_s: 600, tool: "calendar_list", arguments: { days: 7 } });
    expect(w).toEqual({ kind: "只读查询结果", prompt: "有新面试", every: "每 10 分钟", source: 'calendar_list · {"days":7}' });
    expect(watchPlan({ kind: "mail", prompt: "x" }).every).toBe("每 5 分钟");
    expect(watchPlan({ kind: "mail", prompt: "x" }).source).toBe("收件箱");
  });
});
