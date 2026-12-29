import { describe, expect, it } from "vitest";
import type { Event, Turn } from "../api/types";
import { loadRecordings } from "../mock/backend";
import { readHosts } from "../views/BotForm";
import { empty, reduce, type Action } from "./reducer";
import { chatRows, groupRows } from "./selectors";
import { duration, readTrace, usd } from "./trace";
import { BLANK } from "./testing";

const recordings = loadRecordings();
const events = (name: string) => recordings[name]!.frames.filter((f) => f.kind === "event").map((f) => f.data as Event);
const main = (name: string) => events(name).find((e) => e.type === "turn.queued" && e.thread === "main")!.turn!;

describe("what a reply took, from recordings of the real backend", () => {
  it("lists each step once, with the owner's answers", () => {
    const trace = readTrace(main("approval"), events("approval"));
    expect(trace.ended).toBe(true);
    const texts = trace.steps.map((s) => s.text);
    expect(texts[0]).toBe("收到");
    expect(texts.at(-1)).toBe("办完");
    expect(texts.filter((t) => t === "等你确认")).toHaveLength(texts.filter((t) => t === "你确认了").length);
    expect(texts.filter((t) => t === "发送邮件")).toHaveLength(1);
    expect(texts.join()).not.toContain("重启");
    expect(trace.spent).toHaveLength(1);
    expect(trace.spent[0]?.calls).toBe(events("approval").filter((e) => e.type === "model.called").length);
  });

  it("says so when the server restarted", () => {
    expect(readTrace(main("restart"), events("restart")).steps.map((s) => s.text)).toContain("服务重启过，从断的地方接着办");
  });

  it("adds up the bots it handed work to", () => {
    const trace = readTrace(main("team"), events("team"));
    expect(trace.spent.map((s) => s.bot).sort()).toEqual([null, "calendar", "mail", "research"].sort());
    expect(trace.open).toEqual([]);
    expect(trace.steps.filter((s) => s.text.startsWith("派给"))).toHaveLength(3);
  });

  it("keeps small sums readable", () => {
    expect([0, 0.00001, 0.0123, 1.5].map(usd)).toEqual(["$0", "不到 $0.0001", "$0.0123", "$1.50"]);
    expect([0.2, 12, 600, 7200].map(duration)).toEqual(["不到 1 秒", "12 秒", "10 分钟", "2 小时"]);
  });
});

let id = 0;
const ev = (type: string, data: Record<string, unknown>, turn: string | null = null, thread = "main"): Action => ({
  type: "event",
  event: { id: ++id, session: "main", thread, turn, type, at: id, data },
});

describe("a condensed conversation", () => {
  it("draws the line above the Turn that condensed it", () => {
    const s = [
      ev("turn.queued", { request_id: "a" }, "t1"),
      ev("message.committed", { role: "user", content: [{ type: "text", text: "早" }], origin: "owner" }, "t1"),
      ev("turn.succeeded", {}, "t1"),
      ev("turn.queued", { request_id: "b" }, "t2"),
      ev("message.committed", { role: "user", content: [{ type: "text", text: "接着说" }], origin: "owner" }, "t2"),
      ev("context.compacted", { through: 3, summary: "说了早", tainted: false }, "t2"),
    ].reduce(reduce, empty);
    expect(chatRows(s, "main").map((r) => r.kind)).toEqual(["user", "foot", "compacted", "user", "thinking"]);
  });
});

describe("the group", () => {
  const turn = (key: string, bot: string, status: Turn["status"], of: string): Turn => ({
    id: key, session: "main", thread: `th-${bot}`, request_id: `group:${of}:${bot}`, status, wait: null, runs: 1, error: status === "FAILED" ? { code: "x", message: "没连上" } : null, created_at: 1, updated_at: 1,
  });
  const base = reduce(empty, {
    type: "snapshot",
    snapshot: {
      ...BLANK,
      cursor: 5,
      turns: [turn("t1", "mail", "RUNNING", "g1"), turn("t2", "calendar", "FAILED", "g1")],
      threads: ["mail", "calendar"].map((bot) => ({ id: `th-${bot}`, session: "main", bot, parent: null, kind: "member", created_at: 1 })),
      group: { session: "main", members: ["mail", "calendar"], default: "mail" },
      timeline: [{ id: "g1", speaker: "owner", text: "@mail @calendar 周五行吗", hop: 0, tainted: false }],
    },
  });

  it("shows who is still answering and who failed, under the message that asked", () => {
    expect(groupRows(base).map((r) => [r.kind, "bot" in r ? r.bot : ""])).toEqual([["said", ""], ["failed", "calendar"], ["busy", "mail"]]);
  });

  it("shows a sent line once, whichever of receipt and event comes first", () => {
    const sent = reduce(base, { type: "send", request_id: "r1", thread: "@group", text: "那周六呢", at: 1 });
    const said = ev("group.message", { id: "g2", speaker: "owner", text: "那周六呢", hop: 0, tainted: false });
    const lines = (s: typeof sent) => groupRows(s).filter((r) => "text" in r && r.text === "那周六呢").length;
    expect(lines(sent)).toBe(1);
    expect(lines(reduce(sent, said))).toBe(1);
    expect(lines(reduce(reduce(sent, said), { type: "sent", request_id: "r1" }))).toBe(1);
  });
});

describe("sites the owner pastes", () => {
  it("keeps the host and names what is not one", () => {
    expect(readHosts("https://Jobs.Example.com/a?b\nexample.org, 随便")).toEqual({ hosts: ["jobs.example.com", "example.org"], bad: ["随便"] });
  });
});
