import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { carryToNewTask, IDEAS, readRecipe, takeCarried } from "./Tasks";

const recipe = { format: "dqx-method-1", name: "帮我选，也帮我往下排", instructions: "先比，再排。", sections: ["choice", "timeline"] };

describe("a way-of-working file", () => {
  it("reads what DQX wrote", () => {
    expect(readRecipe({ ...recipe, name: "  帮我选  " })).toEqual({ ...recipe, name: "帮我选" });
  });

  it.each([
    ["anything extra", { ...recipe, sources: [] }],
    ["another format", { ...recipe, format: "dqx-method-2" }],
    ["an unknown part", { ...recipe, sections: ["choice", "script"] }],
    ["no name", { ...recipe, name: " " }],
    ["a long name", { ...recipe, name: "长".repeat(81) }],
    ["long steps", { ...recipe, instructions: "长".repeat(2401) }],
    ["a list", [recipe]],
  ])("refuses %s", (_, raw) => {
    expect(readRecipe(raw)).toBeNull();
  });
});

describe("things to try", () => {
  it("each brings its own materials and does not lead with splitting a bill", () => {
    for (const idea of IDEAS) {
      expect(idea.goal.length).toBeGreaterThan(10);
      expect(idea.materials.length).toBeGreaterThan(0);
      expect(idea.get.length).toBeGreaterThan(0);
    }
    expect(IDEAS[0]?.goal).not.toMatch(/分摊|AA/);
    expect(new Set(IDEAS.map((i) => i.id)).size).toBe(IDEAS.length);
  });
});

describe("text carried from another screen", () => {
  const went: unknown[] = [];
  beforeEach(() => {
    const kept = new Map<string, string>();
    vi.stubGlobal("sessionStorage", { getItem: (k: string) => kept.get(k) ?? null, setItem: (k: string, v: string) => kept.set(k, v), removeItem: (k: string) => kept.delete(k) });
    went.length = 0;
  });
  afterEach(() => vi.unstubAllGlobals());

  it("arrives once as a text source and starts the goal when the box was empty", () => {
    carryToNewTask((route) => went.push(route), "看看变化", "盯一行 · 难波", "12/17 980");
    expect(went).toEqual([{ page: "new" }]);
    expect(sessionStorage.getItem("dqx.task.draft")).toBe("看看变化");
    expect(takeCarried()).toEqual([{ key: "carried-盯一行 · 难波", name: "盯一行 · 难波", source: { type: "text", name: "盯一行 · 难波", text: "12/17 980" } }]);
    expect(takeCarried()).toEqual([]);
  });

  it("leaves words the owner typed and has not sent", () => {
    sessionStorage.setItem("dqx.task.draft", "我自己写的");
    carryToNewTask((route) => went.push(route), "看看变化", "工程结果", "改好了");
    expect(sessionStorage.getItem("dqx.task.draft")).toBe("我自己写的");
    expect(takeCarried()).toHaveLength(1);
  });
});
