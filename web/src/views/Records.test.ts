import { describe, expect, it } from "vitest";
import type { Source, Task } from "../api/pages";
import * as demo from "../mock/tools/records";
import { briefLines, currentTrip, habitNumbers, linksOf, parseAsk, shiftDay, spaceSource, tally, tripsOf, yuan, type ViewRow } from "./Records";

const row = (over: Partial<ViewRow>): ViewRow => ({ id: "r", date: "2026-03-10", title: "", summary: "", text: "", ...over });
const TODAY = "2026-03-10";

describe("what an embedded app may ask", () => {
  it("passes a read and a well-formed write", () => {
    expect(parseAsk({ id: 1, op: "read" })).toEqual({ op: "read", id: 1 });
    expect(parseAsk({ id: "a", op: "write", version: 3, value: { "money-desk": {} } })).toEqual({ op: "write", id: "a", version: 3, value: { "money-desk": {} } });
  });

  it("refuses anything else, and answers only what has an id", () => {
    expect(parseAsk(null)).toMatchObject({ op: "bad", id: null });
    expect(parseAsk({ op: "read" })).toMatchObject({ op: "bad", id: null });
    expect(parseAsk({ id: 2, op: "delete" })).toMatchObject({ op: "bad", id: 2 });
    expect(parseAsk({ id: 3, op: "write", version: 1.5, value: {} })).toMatchObject({ op: "bad", id: 3, why: "应用要保存的内容格式不对，没有保存。" });
    expect(parseAsk({ id: 4, op: "write", version: 1, value: [] })).toMatchObject({ op: "bad", id: 4 });
  });
});

describe("the ledger", () => {
  it("totals by direction, groups spending by category, and leaves out rows without an amount", () => {
    const rows = [
      row({ id: "a", title: "火锅", category: "餐饮美食", cents: 26800, direction: "expense" }),
      row({ id: "b", title: "午饭", category: "餐饮美食", cents: 3200, direction: "expense" }),
      row({ id: "c", title: "地铁", category: "交通出行", cents: 600, direction: "expense" }),
      row({ id: "d", title: "工资收入", category: "工资收入", cents: 1250000, direction: "income" }),
      row({ id: "e", title: "没金额", cents: 0, direction: "expense" }),
      row({ id: "f", title: "半分", cents: 10.5, direction: "expense" }),
    ];
    const t = tally(rows);
    expect(t).toMatchObject({ out: 30600, inc: 1250000, loose: 2 });
    expect(t.groups).toEqual([
      { name: "餐饮美食", cents: 30000, n: 2 },
      { name: "交通出行", cents: 600, n: 1 },
    ]);
  });

  it("writes yuan with thousands and two decimals", () => {
    expect(yuan(1250000)).toBe("¥12,500.00");
    expect(yuan(-605)).toBe("-¥6.05");
  });
});

describe("habits", () => {
  it("counts a streak up to yesterday when today is not ticked yet", () => {
    const checks = [-1, -2, -3, -5, -40].map((n) => shiftDay(TODAY, n));
    expect(habitNumbers(checks, TODAY)).toEqual({ streak: 3, in30: 4, total: 5, done: false });
    expect(habitNumbers([TODAY, ...checks], TODAY)).toMatchObject({ streak: 4, done: true });
  });
});

describe("trips", () => {
  const days = (trip: string, from: string, n: number, name: string) =>
    Array.from({ length: n }, (_, i) => row({ id: `${trip}:${shiftDay(from, i)}`, date: shiftDay(from, i), trip: name, planned: i === 1 ? 0 : 2 }));

  it("groups days by trip and picks the one under way, else the next", () => {
    const past = days("old", "2026-01-02", 3, "海边周末");
    const next = days("new", "2026-03-16", 4, "京都赏枫");
    const trips = tripsOf([...next, ...past]);
    expect(trips.map((t) => [t.id, t.name, t.first, t.last])).toEqual([
      ["new", "京都赏枫", "2026-03-16", "2026-03-19"],
      ["old", "海边周末", "2026-01-02", "2026-01-04"],
    ]);
    expect(currentTrip(trips, TODAY)?.id).toBe("new");
    expect(currentTrip(trips, "2026-01-03")?.id).toBe("old");
    expect(currentTrip(trips, "2026-05-01")?.id).toBe("new");
  });

  it("says what comes next and how many days are free", () => {
    const lines = briefLines("travel", days("new", "2026-03-16", 4, "京都赏枫"), TODAY);
    expect(lines[1]).toBe("1 天还没安排");
  });
});

describe("the shelf", () => {
  it("tells how many habits are ticked today and which are not", () => {
    const rows = [row({ title: "喝水", checks: [TODAY] }), row({ title: "读书", checks: [] }), row({ title: "散步" })];
    expect(briefLines("habit", rows, TODAY)).toEqual(["今天打卡 1 / 3", "还没打：读书、散步"]);
  });

  it("finds the open tasks that read a book, whole or one row", () => {
    const src = (over: object): Source => ({ id: "s", type: "space", name: "", text: "", url: "", truncated: false, ...over });
    const task = (id: string, sources: Source[], archived = false, updated = 1) => ({ id, sources, archived, updated }) as Task;
    const links = linksOf(
      [
        task("t1", [src({ instance: "b1" })], false, 1),
        task("t2", [src({ instance: "b1", row: "r9" }), src({ instance: "b2" })], false, 5),
        task("t3", [src({ instance: "b1" })], true),
        task("t4", [src({ type: "url", url: "https://example.com" })]),
      ],
      "b1",
    );
    expect(links.map((l) => [l.task.id, l.rows, l.whole])).toEqual([
      ["t2", ["r9"], false],
      ["t1", [], true],
    ]);
  });
});

describe("handing a book to DQX", () => {
  it("names the row it narrows to, and sends no row for the whole book", () => {
    expect(spaceSource("b1", "家里的账", { id: "m3", title: "电费" })).toEqual({ type: "space", instance: "b1", name: "家里的账 · 电费", row: "m3" });
    expect(spaceSource("b1", "家里的账", null)).toEqual({ type: "space", instance: "b1", name: "家里的账" });
  });

  it("keeps the name within the server's 255 characters", () => {
    const source = spaceSource("b1", "账".repeat(300), null) as unknown as { name: string };
    expect([...source.name]).toHaveLength(255);
  });
});

describe("the demo books", () => {
  it("answers every path the screen reads, and a new book can be opened", () => {
    const lib = demo.GET["/spaces"] as { instances: { id: string }[] };
    for (const { id } of lib.instances) {
      const at = `/spaces/${encodeURIComponent(id)}`;
      const view = demo.GET[`${at}/view`] as { rows: ViewRow[] };
      expect(view.rows.length).toBeGreaterThan(0);
      expect(demo.GET[`${at}/summary`]).toBeDefined();
      for (const r of view.rows) expect(demo.GET[`${at}/summary/${encodeURIComponent(r.id)}`]).toBeDefined();
    }
    const made = demo.POST("/spaces", { request_id: "x", kind: "habit-tracker", title: "" }) as { id: string; version: number };
    expect(made.version).toBe(0);
    expect(demo.GET[`/spaces/${made.id}/view`]).toMatchObject({ rows: [] });
    expect(demo.POST("/jobs", {})).toBeUndefined();
  });
});
