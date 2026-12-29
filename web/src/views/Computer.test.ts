import { describe, expect, it } from "vitest";
import type { Task } from "../api/pages";
import { pixel, readable, scrollAmount, span, wheelAmount } from "./Computer";

const task = (id: string, sources: Partial<Task["sources"][number]>[], archived = false) =>
  ({ id, archived, sources: sources.map((s, i) => ({ id: `s${i}`, type: "text", name: `资料${i}`, text: "", url: "", truncated: false, ...s })) }) as Task;

describe("the computer screen", () => {
  it("lands a point of the shown picture on a pixel the server accepts", () => {
    expect(pixel(0, 1024)).toBe(0);
    expect(pixel(0.5, 1024)).toBe(512);
    expect(pixel(1, 1024)).toBe(1023);
    expect(pixel(1.2, 768)).toBe(767);
    expect(pixel(-0.1, 768)).toBe(0);
  });

  it("keeps a scroll within one screen and in whole pixels", () => {
    expect(scrollAmount(2000)).toBe(768);
    expect(scrollAmount(-900)).toBe(-768);
    expect(scrollAmount(120.4)).toBe(120);
    expect(scrollAmount(0.2)).toBe(0);
  });

  it("turns a small wheel nudge into a few lines and a page of lines into one screen", () => {
    expect(wheelAmount(4, false, 1)).toBe(120);
    expect(wheelAmount(-4, false, 1)).toBe(-120);
    expect(wheelAmount(100, false, 2)).toBe(600);
    expect(wheelAmount(3, true, 1)).toBe(288);
    expect(wheelAmount(400, false, 2)).toBe(768);
    expect(wheelAmount(0, false, 1)).toBe(0);
  });

  it("offers open tasks with text to read, and files whose text stays on the server", () => {
    const tasks = [
      task("a", [{ text: "  " }, { text: "报价" }]),
      task("b", [{ type: "file", text: undefined }]),
      task("c", [{ text: "" }]),
      task("d", [{ text: "归档的" }], true),
    ];
    expect(readable(tasks).map((c) => [c.task.id, c.sources.map((s) => s.id)])).toEqual([
      ["a", ["s1"]],
      ["b", ["s0"]],
    ]);
  });

  it("keeps the paragraph range inside the passage when no paragraph is whole", () => {
    expect(span({ first: 3, last: 9, total: 30 })).toEqual({ first: 3, last: 9, total: 30 });
    expect(span({ first: null, last: null, total: 30 })).toEqual({ first: 1, last: 1, total: 30 });
    expect(span({ first: 28, last: 40, total: 30 })).toEqual({ first: 28, last: 30, total: 30 });
  });
});
