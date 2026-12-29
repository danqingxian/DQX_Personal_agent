import { describe, expect, it } from "vitest";
import { Rejected } from "../../api/errors";
import type { Handoff, Method, Picked, Postcard, Recipe } from "../../api/pages";
import { tools } from "../tools";

// Through the same entry point the demo backend uses, so a path another screen claims would show up here.
const post = <T>(path: string, body: unknown) => tools("POST", path, body) as T;

describe("the task page's tools in the demo", () => {
  it("gives a recipe for a demo page", () => {
    expect((tools("GET", "/pages/p1/recipe") as Recipe).sections).toContain("choice");
  });

  it("previews a calendar file from what was ticked", () => {
    const file = post<Handoff>("/pages/p1/handoff", { revision: 1, format: "ics", title: "去杭州", rows: [{ id: "d1", label: "第一天", text: "坐船" }], start: "2027-01-08T14:00", end: "2027-01-08T18:00", timezone: "Asia/Shanghai" });
    expect(file.filename).toBe("DQX.ics");
    expect(file.preview).toMatchObject({ title: "去杭州", start: "2027-01-08T14:00", timezone: "Asia/Shanghai" });
    expect(atob(file.base64)).toContain("SUMMARY:");
  });

  it("makes a card whose reply comes back as the same choice", () => {
    const card = post<Postcard>("/pages/p1/postcard", { revision: 1, title: "帮我挑一个", group: "hotel", rows: ["d1"], showText: false, showTag: false, showAmount: true });
    expect(card.options.map((o) => o.label)).toEqual(["湖滨", "灵隐"]);
    expect(card.options[1]?.lines[0]?.text).toContain("茶馆");
    const picked = post<Picked>("/pages/p1/pick", { revision: 1, text: `好呀 ${card.options[1]?.reply ?? ""}` });
    expect(picked).toMatchObject({ row: "h2", label: "灵隐" });
  });

  it("refuses a reply without its code", () => {
    expect(() => post("/pages/p1/pick", { revision: 1, text: "我选灵隐" })).toThrow(Rejected);
  });

  it("offers a saved method only for a matching goal", () => {
    expect(post<Method[]>("/methods/suggest", { goal: "比一下两家印刷报价" })).toHaveLength(1);
    expect(post<Method[]>("/methods/suggest", { goal: "带爸妈去杭州" })).toEqual([]);
  });

  it("keeps a saved method on the shelf and stops it", () => {
    const saved = post<Method>("/methods", { request_id: "r1", project: "p1", revision: 1, title: "家人出行先挑电梯", rule: "车站选有电梯的出口。", when: "带老人出行" });
    const stopped = post<Method>("/methods", { request_id: "r2", id: saved.id, version: saved.version, active: false });
    expect(stopped).toMatchObject({ title: "家人出行先挑电梯", version: 2, active: false });
    expect((tools("GET", "/methods") as Method[])[0]).toMatchObject({ id: saved.id, active: false });
  });

  it("leaves other paths to the server's 404", () => {
    expect(() => tools("GET", "/pages/p1/destinations/s1")).toThrow(/演示版里没有/);
  });
});
