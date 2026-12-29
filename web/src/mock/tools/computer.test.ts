import { describe, expect, it } from "vitest";
import { Rejected } from "../../api/errors";
import type { Frame } from "../../views/Computer";
import { GET, POST } from "./computer";

const post = (body: object) => POST("/computer", body);
const on = (f: Frame, action: string, more: object = {}) => post({ action, session: f.session, version: f.version, ...more }) as Frame;

describe("the demo computer", () => {
  it("is available and owns only its own path", () => {
    expect(GET["/computer"]).toMatchObject({ available: true, targets: [{ id: "osaka" }] });
    expect(POST("/jobs", {})).toBeUndefined();
    expect(() => post({ action: "open", target: "https://example.org" })).toThrow(Rejected);
  });

  it("stops at the dinner slots, lets the owner pick, and reads the choice back", () => {
    const start = post({ action: "open", target: "osaka" }) as Frame;
    expect(start).toMatchObject({ owner: "dqx", canNext: true, needsOwner: false });
    expect(start.image.startsWith("data:image/svg+xml")).toBe(true);
    const slots = on(start, "next");
    expect(slots).toMatchObject({ canNext: false, needsOwner: true });
    expect(() => on(start, "takeover")).toThrow("画面有变化");
    expect(() => on(slots, "click", { x: 726, y: 443 })).toThrow("请先接管");
    const mine = on(slots, "takeover");
    expect(() => on(mine, "extract")).toThrow("请先交还");
    const picked = on(on(mine, "click", { x: 726, y: 443 }), "click", { x: 260, y: 443 });
    const back = on(picked, "release");
    expect(back).toMatchObject({ owner: "dqx", needsOwner: false });
    expect(back.source.text).toContain("已选 17:00");
    expect(on(back, "close")).toEqual({ closed: true });
    expect(() => on(back, "read")).toThrow("已关闭");
  });

  it("finds a word, marks paragraphs and brings back only the marked text", () => {
    const start = post({ action: "snapshot", id: "p1", revision: 1, source: "s0" }) as Frame;
    expect(start).toMatchObject({ first: 1, total: 28, pinned: [] });
    const found = on(start, "locate", { query: "灵隐山居" });
    expect(found.first).toBe(10);
    expect(found.note).toMatch(/^定位到第 10 段/);
    const mine = on(found, "takeover");
    const one = on(mine, "click", { x: 300, y: 124 + 46 + 10 });
    expect(one.pinned).toEqual([11]);
    const two = on(on(one, "click", { x: 300, y: 135 }), "release");
    expect(two.pinned).toEqual([10, 11]);
    const taken = on(two, "extract") as unknown as Frame["source"];
    expect(taken.text.split("\n").slice(1)).toEqual(["灵隐山居 · 双床房 720 元/晚，含早。", "灵隐山居 · 去寺里走路十分钟，离地铁远。"]);
    on(two, "close");
  });
});
