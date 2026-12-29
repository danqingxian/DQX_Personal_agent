import { afterEach, describe, expect, it, vi } from "vitest";
import { Rejected } from "../../api/errors";
import type { Catalog, Detail } from "../../views/Engineering";
import { GET, POST } from "./jobs";

const write = (path: string, body: Record<string, unknown>) => POST(path, { request_id: crypto.randomUUID(), ...body }) as Detail;

describe("the demo's engineering jobs", () => {
  afterEach(() => vi.useRealTimers());

  it("lists a job in each state with one engineer installed", () => {
    const cat = GET["/jobs"] as Catalog;
    expect(cat.runners.map((r) => r.available)).toEqual([true, false]);
    expect(cat.jobs.map((j) => j.state)).toEqual(["review", "ready", "accepted"]);
    expect(cat.jobs.every((j) => GET[`/jobs/${j.id}`])).toBe(true);
  });

  it("goes from a new copy through an authorized run to a version that can be taken and downloaded", () => {
    vi.useFakeTimers();
    const made = write("/jobs", { name: "时钟加分钟", runner: "codex", goal: "修好", check: "python", project: "", example: true });
    const path = `/jobs/${made.id}`;
    expect(made.state).toBe("review");
    expect(() => write(path, { revision: made.revision, action: "run" })).toThrow(Rejected);
    expect(() => write(path, { revision: made.revision, action: "run", authorized: true, runner: "dsh" })).toThrow(/DeepSeek Harness/);
    const { state, revision } = write(path, { revision: made.revision, action: "run", authorized: true });
    expect(state).toBe("running");
    vi.advanceTimersByTime(2_000);
    // Progress is not a change of the job: stopping still works on the revision the page holds.
    expect((GET[path] as Detail).steps.length).toBe(3);
    expect((GET[path] as Detail).revision).toBe(revision);
    vi.advanceTimersByTime(4_000);
    const ready = GET[path] as Detail;
    expect(ready.state).toBe("ready");
    expect(ready.versions[0]?.verdict).toBe("pass");
    expect(() => write(path, { action: "download", version: 1 })).toThrow(/先核对/);
    const taken = write(path, { revision: ready.revision, action: "accept" });
    expect(taken.versions[0]?.accepted).toBe(true);
    expect(write(path, { action: "download", version: 1 })).toMatchObject({ name: expect.stringMatching(/v1\.zip$/) });
  });
});
