import { describe, expect, it } from "vitest";
import { Rejected } from "../api/errors";
import { tools } from "../mock/tools";
import { canon, count, kitOf, kitProblems, methodProblem, roleFor, routineText, safeName, sortMethods, tags, toBase64, whenOf, type Kit, type Method } from "./Helpers";

const kit = (over: Partial<Kit> = {}): Kit => ({
  format: "dqx-kit-1",
  title: "周末出行小队",
  rule: "先列两三个去处。",
  roles: [{ name: "主笔", task: "写成一页。" }],
  needs: [],
  sections: ["note"],
  ...over,
});

const method = (over: Partial<Method>): Method => ({
  id: "m",
  version: 1,
  project: "p",
  title: "t",
  rule: "r",
  when: "w",
  except: "",
  example: "",
  active: true,
  at: 0,
  ...over,
});

describe("team files", () => {
  it("compares files whatever order their keys came in", () => {
    expect(canon({ b: 1, a: [{ y: 2, x: 1 }] })).toBe(canon({ a: [{ x: 1, y: 2 }], b: 1 }));
    expect(canon({ a: 1, b: undefined })).toBe(canon({ a: 1 }));
    expect(canon({ a: "1" })).not.toBe(canon({ a: 1 }));
  });

  it("accepts a complete kit and names each problem in plain words", () => {
    expect(kitProblems(kit())).toEqual([]);
    expect(kitProblems(kit({ title: " " }))).toEqual(["标题写 1 到 60 个字。"]);
    expect(kitProblems(kit({ roles: [{ name: "Ann", task: "a" }, { name: "ann", task: "b" }] }))).toEqual(["有两位都叫「ann」。"]);
    expect(kitProblems(kit({ roles: [{ name: "主笔", task: "" }] }))).toEqual(["主笔的分工写 1 到 800 个字。"]);
    expect(kitProblems(kit({ sections: [] }))).toEqual(["页面里至少留一种内容。"]);
    const four = Array.from({ length: 4 }, (_, i) => ({ name: `第${i}位`, task: "x" }));
    expect(kitProblems(kit({ roles: four }))).toContain("小队要有 1 到 3 位。");
  });

  it("counts characters the way the server does", () => {
    expect(count("😀好")).toBe(2);
    expect(kitProblems(kit({ title: "😀".repeat(60) }))).toEqual([]);
    expect(kitProblems(kit({ title: "😀".repeat(61) }))).toEqual(["标题写 1 到 60 个字。"]);
  });

  it("sends only the fields the server takes", () => {
    const form = { title: "t", rule: "r", roles: [{ name: "n", task: "k", from: "research" }], needs: ["page"], sections: ["note" as const] };
    expect(kitOf(form, null)).toEqual({ format: "dqx-kit-1", title: "t", rule: "r", roles: [{ name: "n", task: "k" }], needs: ["page"], sections: ["note"] });
    expect(kitOf(form, { kind: "interval", seconds: 3600 }).routine).toEqual({ kind: "interval", seconds: 3600 });
  });

  it("fills a helper's role from shipped words only", () => {
    expect(roleFor("research", [])).toEqual({ name: "资料 bot", task: "替你查，附上出处" });
    expect(roleFor("bot-1a2b", []).name).toBe("核对搭档");
    expect(roleFor("bot-1a2b", [{ name: "核对搭档", task: "" }]).name).toBe("比较搭档");
    expect(roleFor("", [{ name: "核对搭档", task: "" }, { name: "比较搭档", task: "" }])).toEqual({ name: "", task: "" });
  });

  it("names the file after the title without characters a file system refuses", () => {
    expect(safeName("周末/出行: 小队")).toBe("周末 出行 小队");
    expect(safeName(" / ")).toBe("小队");
  });

  it("says when a schedule runs", () => {
    expect(routineText({ kind: "interval", seconds: 7200 })).toBe("每 2 小时一次");
    expect(routineText({ kind: "cron", expression: "0 9 * * 1" })).toBe("按时间表 0 9 * * 1");
    const r = { key: "k", name: "n", prompt: "", supported: true, reason: "" };
    expect(whenOf({ ...r, schedule: { kind: "cron", expression: "0 8 * * *" }, description: "每天 08:00 · Asia/Shanghai" })).toBe("每天 08:00 · Asia/Shanghai");
    expect(whenOf({ ...r, schedule: { kind: "interval", seconds: 86400 } })).toBe("每 1 天");
    expect(whenOf({ ...r, schedule: { kind: "event", event: "gmail.new_message" } })).toBe("gmail.new_message");
  });

  it("encodes a large template file in slices", () => {
    const bytes = Uint8Array.from({ length: 0x8000 * 2 + 5 }, (_, i) => i % 256);
    expect(Uint8Array.from(atob(toBase64(bytes)), (c) => c.charCodeAt(0))).toEqual(bytes);
  });
});

describe("做法", () => {
  it("splits when and except on the separators people type", () => {
    expect(tags("带老人出行、全家旅行, 周末；\n短途")).toEqual(["带老人出行", "全家旅行", "周末", "短途"]);
    expect(tags(" ，、")).toEqual([]);
  });

  it("asks for the first missing field", () => {
    const ok = { title: "t", rule: "r", when: "旅行", except: "" };
    expect(methodProblem(ok)).toBe("");
    expect(methodProblem({ ...ok, title: "" })).toBe("给这条做法起个名字。");
    expect(methodProblem({ ...ok, when: "、，" })).toBe("写下哪些时候用。");
    expect(methodProblem({ ...ok, except: "x".repeat(121) })).toBe("例外最多 120 字。");
  });

  it("lists the ones in use first, newest first", () => {
    const list = [method({ id: "old", at: 1 }), method({ id: "off", at: 9, active: false }), method({ id: "new", at: 5 })];
    expect(sortMethods(list).map((m) => m.id)).toEqual(["new", "old", "off"]);
  });
});

describe("demo answers", () => {
  it("keeps an edited and a stopped 做法 in the list it serves", () => {
    const [first] = tools("GET", "/methods") as Method[];
    if (!first) throw new Error("the demo has no 做法");
    const edited = tools("POST", "/methods", { request_id: "r1", project: "p", revision: 1, title: "改过的", rule: first.rule, when: first.when, except: "", id: first.id, version: first.version }) as Method;
    expect(edited.version).toBe(first.version + 1);
    expect(() => tools("POST", "/methods", { request_id: "r2", id: first.id, version: first.version, active: false })).toThrow(Rejected);
    const stopped = tools("POST", "/methods", { request_id: "r3", id: first.id, version: edited.version, active: false }) as Method;
    expect(stopped.active).toBe(false);
    const listed = (tools("GET", "/methods") as Method[]).find((m) => m.id === first.id);
    expect(listed).toMatchObject({ title: "改过的", active: false, version: edited.version + 1 });
  });

  it("exports the kit that was previewed and installs one from a file", () => {
    const sent = kit({ title: "演示小队", roles: [{ name: "主笔", task: "写成一页。" }, { name: "核对搭档", task: "核对出处。" }] });
    const offer = tools("POST", "/kits/preview", { kit: sent }) as { preview: string; kit: Kit; roles: { instructions: string }[] };
    expect(offer.roles[0]?.instructions).toContain("协作者 核对搭档：核对出处。");
    expect(canon(tools("POST", "/kits/export", { preview: offer.preview }))).toBe(canon(offer.kit));

    const before = (tools("GET", "/kits") as unknown[]).length;
    const incoming = tools("POST", "/kits/preview", { payload: JSON.stringify(sent) }) as { preview: string };
    tools("POST", "/kits/install", { preview: incoming.preview, request_id: "r4" });
    expect((tools("GET", "/kits") as unknown[]).length).toBe(before + 1);
    expect(() => tools("POST", "/kits/preview", { payload: "{}" })).toThrow(Rejected);
  });
});
