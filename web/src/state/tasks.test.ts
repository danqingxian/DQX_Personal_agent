import { describe, expect, it } from "vitest";
import type { Backend } from "../api/client";
import { Rejected } from "../api/errors";
import type { Task } from "../api/pages";
import type { Env } from "./store";
import { explain, linksIn, taskLine, TaskStore } from "./tasks";

const task = (over: Partial<Task> = {}): Task => ({
  id: "p1", revision: 3, edition: 1, goal: "排行程", title: "杭州三天", summary: "少走路", sections: [], sources: [], changes: [], headline: "", status: "ready",
  error: "", watch: false, archived: false, unread: false, updated: 1, checked: null, ...over,
});
let n = 0;
const env: Env = { now: () => 0, sleep: () => Promise.resolve(), requestId: () => `r${++n}` };
const make = (over: Partial<Backend>) => new TaskStore({ tasks: () => Promise.resolve({ pages: [task()], cursor: 5 }), ...over } as Backend, env, () => undefined);

describe("tasks", () => {
  it("sends the same request again when its answer was lost", async () => {
    const sent: string[] = [];
    const store = make({
      createTask: (id) => {
        sent.push(id);
        return sent.length === 1 ? Promise.reject(new TypeError("network")) : Promise.resolve({ id: "p1" });
      },
    });
    expect(await store.create({ goal: "x", sources: [], watch: false })).toBe("p1");
    expect(sent).toHaveLength(2);
    expect(sent[0]).toBe(sent[1]);
  });

  it("reads a page again when the change was made on an old version", async () => {
    let reads = 0;
    const store = make({
      tasks: () => (reads++, Promise.resolve({ pages: [task({ revision: 4 })], cursor: 6 })),
      changeTask: () => Promise.reject(new Rejected(409, { code: "item_conflict", message: "旧" })),
    });
    expect(await store.change(task(), { action: "toggle", row: "a" })).toContain("刚更新过");
    expect(reads).toBe(1);
    expect(store.getState().list[0]?.revision).toBe(4);
  });

  it("waits for the version its first change made before sending a second", async () => {
    let revision = 3;
    const sent: number[] = [];
    const store = make({
      tasks: () => Promise.resolve({ pages: [task({ revision })], cursor: revision }),
      changeTask: (_id, _request, on) => {
        sent.push(on);
        if (on !== revision) return Promise.reject(new Rejected(409, { code: "item_conflict", message: "旧" }));
        revision++;
        return Promise.resolve();
      },
    });
    const both = [store.change(task(), { action: "toggle", row: "a" }), store.change(task(), { action: "toggle", row: "b" })];
    expect(await Promise.all(both)).toEqual([null, null]);
    expect(sent).toEqual([3, 4]);

    // DQX wrote a new version meanwhile: a request for more still stands.
    revision = 9;
    expect(await store.change(task(), { action: "refine", text: "只看含早的" })).toBeNull();
    expect(sent).toEqual([3, 4, 5, 9]);
  });

  it("never goes back to an older list", async () => {
    const answers = [{ pages: [task({ title: "新" })], cursor: 9 }, { pages: [task({ title: "旧" })], cursor: 8 }];
    const store = make({ tasks: () => Promise.resolve(answers.shift() ?? { pages: [], cursor: 0 }), changeTask: () => Promise.resolve() });
    await store.change(task(), { action: "refresh" });
    await store.change(task(), { action: "refresh" });
    expect(store.getState().list[0]?.title).toBe("新");
  });

  it("shows the server's own words for a refusal", () => {
    expect(explain(new Rejected(422, { code: "invalid", message: "一件事最多可以选 8 份资料。" }))).toBe("一件事最多可以选 8 份资料。");
  });

  it("stops following a file the server no longer keeps, and reports other failures", async () => {
    const gone = make({ updateFile: () => Promise.reject(new Rejected(404, { code: "not_found", message: "没有" })) });
    expect(await gone.update("f1", "YQ==")).toBe(false);
    const refused = make({ updateFile: () => Promise.reject(new Rejected(422, { code: "invalid_request", message: "读不了" })) });
    await expect(refused.update("f1", "YQ==")).rejects.toThrow();
  });

  it("finds links in a sentence without the punctuation after them, once each", () => {
    expect(linksIn("看 https://a.com/x，再看 https://a.com/x 和 http://b.com")).toEqual([{ type: "url", url: "https://a.com/x" }]);
  });

  it("says what state a task is in before what changed", () => {
    expect(taskLine(task({ status: "error", error: "读不了", headline: "好了" }))).toEqual({ text: "读不了", tone: "bad" });
    expect(taskLine(task({ status: "writing", unread: true })).tone).toBe("busy");
    expect(taskLine(task({ unread: true, headline: "换了茶馆" }))).toEqual({ text: "换了茶馆", tone: "new" });
  });
});
