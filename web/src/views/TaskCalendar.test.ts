import { describe, expect, it } from "vitest";
import { calendarProblem, emptyEntry, suggestCalendar } from "./TaskTools";

const row = {
  label: "日历条目",
  text: [
    "标题：河湾看鸟（小码头）",
    "日期：2026-12-20",
    "时间：07:45-09:55（新加坡时间）",
    "地点：河湾自然社 东门集合",
    "备注：08:15开始，09:45散场，步行10分钟到公交站；带52元现金，无押金。",
  ].join("\n"),
};
const event = {
  title: "河湾看鸟（小码头）",
  day: "2026-12-20", endDay: "2026-12-20",
  from: "07:45", until: "09:55", zone: "Asia/Singapore",
};

describe("calendar wording selected for export", () => {
  it("keeps the postcard's full interval instead of choosing today's date or times in the notes", () => {
    expect(suggestCalendar([row])).toEqual(event);
    expect(suggestCalendar([{ ...row, text: row.text.replace("12-20", "12-20 周日") }])).toEqual(event);
    expect(suggestCalendar([{ ...row, text: row.text.replaceAll("\n", " · ") }])).toEqual(event);
  });

  it("keeps a firm time even if the meeting place still needs a booking", () => {
    const text = "标题：五人双打\n日期：2026 年 12 月 23 日（周三）\n时间：19:30–21:30（新加坡时间，UTC+8）\n地点：社区球馆\n备注：场地尚未预订，待确认。";
    expect(suggestCalendar([{label:"球馆",text}])).toEqual({
      title:"五人双打", day:"2026-12-23", endDay:"2026-12-23", from:"19:30", until:"21:30", zone:"Asia/Singapore",
    });
    for (const rejected of [text.replace("UTC+8","UTC+9"), text.replace("场地尚未预订","时间"), text+"改期了"]) {
      expect(suggestCalendar([{label:"球馆",text:rejected}])).toBeNull();
    }
  });

  it("only considers the selected, possibly redacted wording", () => {
    expect(suggestCalendar([])).toBeNull();
    expect(suggestCalendar([{ ...row, label:"2026-12-19 旧安排" }])).toBeNull();
    expect(suggestCalendar([row, row])).toBeNull();
    const text = row.text.replace(event.title, "吃饭").replace("09:55", "10:30");
    expect(suggestCalendar([{ ...row, text }])).toEqual({ ...event, title: "吃饭", until: "10:30" });
    expect(suggestCalendar([{ ...row, text: "周日吃饭，时间另约" }])).toBeNull();
  });

  it.each([
    "2026-12-20 周日 07:45–09:55（新加坡时间）",
    "2026年12月20日（星期日）7：45 至 9：55 Asia/Singapore",
    "2026/12/20 周天 7:45—9:55\n时区：Asia/Singapore",
  ])("recognizes an absolute date with a single time span in %s", (text) => {
    expect(suggestCalendar([{ label: event.title, text }])).toEqual(event);
  });

  it("takes a projected timed event from DQX's own calendar reader, even across midnight", () => {
    const text = "2026-12-20 23:45:00 Asia/Tokyo 至 2026-12-21 01:10:00 Asia/Tokyo 回家 · 地点 大阪";
    expect(suggestCalendar([{ ...row, text }])).toEqual({
      ...event, title: "回家", from: "23:45", endDay: "2026-12-21", until: "01:10", zone: "Asia/Tokyo",
    });
    expect(suggestCalendar([{ ...row, text: text.replace("23:45:00", "23:45:30") }])).toBeNull();
    expect(suggestCalendar([{ ...row, text: text.replace("Asia/Tokyo", "UTC") }])).toBeNull();
    expect(suggestCalendar([{ ...row, text: text.replaceAll("Asia/Tokyo", "浮动时间") }])).toBeNull();
  });

  it("imports a named multi-line event with both dates and checks the weekday and zone", () => {
    const text = "标题：羽毛球双打｜B 场（待订场）\n开始：2026-12-23 19:30\n结束：2026-12-23 21:30\n时区：新加坡（UTC+8）\n地点：社区球馆 2 号场\n备注：5 人确认全程。场地尚未预订。";
    const label = "12 月 23 日（周三）";
    expect(suggestCalendar([{label, text}])).toEqual({
      title:"羽毛球双打｜B 场（待订场）", day:"2026-12-23", endDay:"2026-12-23", from:"19:30", until:"21:30", zone:"Asia/Singapore"
    });
    expect(suggestCalendar([{label, text:text.replace("+8","+9")}])).toBeNull();
    expect(suggestCalendar([{label:label.replace("三","五"),text}])).toBeNull();
    expect(suggestCalendar([{label, text:text + "\n开始：2026-12-23 18:30"}])).toBeNull();
  });

  it("uses a single range followed by a local zone and a venue, rejecting competing times", () => {
    const text = "2026 年 12 月 23 日（周三）19:30–21:30，新加坡当地时间，社区球馆 2 号场。建议每局换人。";
    const label = "B 场 · 周三晚";
    expect(suggestCalendar([{label,text}])).toEqual({
      title: label, day:"2026-12-23", endDay:"2026-12-23", from:"19:30", until:"21:30", zone:"Asia/Singapore"
    });
    expect(suggestCalendar([{label, text:text + "或 20:30–22:30"}])).toBeNull();
  });

  it("offers no timezone guess if the line contains no zone", () => {
    const entry = suggestCalendar([{ label: event.title, text: "2026-12-20 07:45–09:55" }]);
    expect(entry).toEqual({ ...event, zone: "" });
    expect(calendarProblem(entry!)).toMatch(/时区/);
    expect(calendarProblem({ ...entry!, zone: "Asia/Singapore" })).toBe("");
  });

  it.each([
    "2026-02-29 07:45-09:55",
    "2026-12-117:45–09:55",
    "下午 2026-12-20 07:45-09:55",
    "2026-12-20 07:45–09:55，改到 10:00",
    "日期：2026-12-20\n时间：07:45–09:55\n备注：改成 08:15",
    "2026-12-20 周一 07:45-09:55",
    "2026-12-20 07:45",
    "2026-12-20 23:45-01:10",
    "2026-12-20 07:45-07:45",
    "2026-12-20 07:45-24:01",
    "2026-12-20 07:60-09:55",
    "2026-12-20 07:45-09:55 CST",
    "2026-12-20 07:45-09:55 Asia/Unknown",
    "2026-12-20 07:45-09:55（新加坡时间） 北京时间",
    "2026-12-20 下午 07:45-09:55",
    "2026-12-20 07:45-09:55 或者 08:45-10:55",
    "2026-12-20 周日（全天）",
    "周日 07:45–09:55",
    "12月20日 07:45–09:55",
    "取消 2026-12-20 07:45-09:55",
    "日期：2026-12-20\n时间：07:45–09:55\n备注：08:45-10:55",
    "日期：2026-12-20\n时间：07:45–09:55\n备注：2026-12-21",
    "日期：2026-12-20\n时间：07:45–09:55\n时间：08:45-10:55",
  ])("does not offer an ambiguous or invalid suggestion for %s", (text) => {
    expect(suggestCalendar([{ label: event.title, text }])).toBeNull();
  });

  it("blocks unfilled or invalid manual fields and allows explicit overnight entries", () => {
    expect(calendarProblem(emptyEntry)).toMatch(/日期/);
    for (const k of ["day", "from", "endDay", "until", "zone"]) {
      expect(calendarProblem({ ...event, [k]: "" })).not.toBe("");
    }
    expect(calendarProblem({ ...event, zone: "CST" })).toMatch(/时区/);
    expect(calendarProblem({ ...event, endDay: "2026-12-19" })).toMatch(/结束/);
    expect(calendarProblem({ ...event, until:"00:15", endDay:"2026-12-21" })).toBe("");
    expect(calendarProblem({ ...event, day:"2028-02-29", endDay:"2028-02-29" })).toBe("");
    expect(calendarProblem({ ...event, day:"2026-02-29" })).toMatch(/日期/);
  });
});
