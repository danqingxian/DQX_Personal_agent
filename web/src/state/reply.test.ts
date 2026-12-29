import { describe, expect, it } from "vitest";
import { isoToLocalInput, localToIso, progressText, readDeadline, replyPlan, weekdayName } from "./describe";

describe("reply deadline", () => {
  it("names the weekday from the written date, whatever this device's zone", () => {
    const d = readDeadline("2026-12-18T15:00:00+08:00");
    expect(d?.wall).toBe("2026年12月18日 周五 15:00");
    expect(d?.offset).toBe("UTC+08:00");
    expect(d?.weekday).toBe(5);
    expect(readDeadline("2026-12-20T23:30:00-05:00")?.weekday).toBe(7);
    expect(readDeadline("not a time")).toBeNull();
    expect(weekdayName(7)).toBe("周日");
    expect(weekdayName(8)).toBeNull();
  });

  it("round-trips a datetime-local value with this device's offset", () => {
    const iso = localToIso("2026-12-18T15:00");
    expect(iso).toMatch(/^2026-12-18T15:00:00[+-]\d\d:\d\d$/);
    expect(isoToLocalInput(iso)).toBe("2026-12-18T15:00");
    expect(localToIso("")).toBeNull();
  });
});

describe("track_reply plan", () => {
  const base = { title: "等回信", prompt: "对方回复面试时间", deadline: "2026-12-18T15:00:00+08:00", weekday: 4 };
  it("shows the whole draft and flags a weekday that does not match", () => {
    const p = replyPlan({ ...base, draft_to: "hr@localhost", draft_subject: "跟进", draft_body: "第一行\n第二行" });
    expect(p.draft?.body).toBe("第一行\n第二行");
    expect(p.weekdayClash).toBe(true);
    expect(p.draftPartial).toBe(false);
  });
  it("calls a half-given draft partial and shows none", () => {
    const p = replyPlan({ ...base, draft_to: "hr@localhost" });
    expect(p.draft).toBeNull();
    expect(p.draftPartial).toBe(true);
  });
});

describe("watch progress", () => {
  it("never reads a problem as no mail, and says when the last full check was", () => {
    const t = progressText({ checked: 3, pending: 1, more: true, through: null, problem: "邮箱连接失败" });
    expect(t.blocked).toBe(true);
    expect(t.lines.join("|")).toContain("还没有完整查完过一次");
    expect(t.lines.join("|")).toContain("不代表没有来信");
  });
});
