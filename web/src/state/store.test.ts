import { describe, expect, it } from "vitest";
import type { Backend } from "../api/client";
import { Rejected } from "../api/errors";
import type { StreamHandlers } from "../api/stream";
import type { Event, Snapshot, SubmitReceipt } from "../api/types";
import { requestId, Store, type Env } from "./store";
import { BLANK } from "./testing";

const snapshot: Snapshot = { ...BLANK, cursor: 3 };

function env(): Env & { slept: number[] } {
  let n = 0;
  const slept: number[] = [];
  return {
    slept,
    now: () => 1,
    sleep: async (ms) => void slept.push(ms),
    requestId: () => `r${++n}`,
  };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

describe("sending", () => {
  it("retries with the same request id, then succeeds", async () => {
    const seen: string[] = [];
    let failures = 2;
    const backend = {
      submit: async (_s: string, _t: string, request_id: string): Promise<SubmitReceipt> => {
        seen.push(request_id);
        if (failures-- > 0) throw new TypeError("network down");
        return { turn: {} as SubmitReceipt["turn"] };
      },
    } as unknown as Backend;
    const e = env();
    const store = new Store(backend, () => {}, e);
    store.send("你好");
    await settle();
    expect(seen).toEqual(["r1", "r1", "r1"]);
    expect(e.slept).toEqual([500, 1_000]);
    expect(store.getState().outgoing[0]?.failed).toBe(false);
  });

  it("marks the message unsent when the server rejects it", async () => {
    const backend = {
      submit: async () => {
        throw new Rejected(409, { code: "request_id_conflict", message: "" });
      },
    } as unknown as Backend;
    const store = new Store(backend, () => {}, env());
    store.send("你好");
    await settle();
    expect(store.getState().outgoing[0]?.failed).toBe(true);
  });
});

describe("following the stream", () => {
  it("loads the snapshot once and reconnects from the latest cursor", async () => {
    const afters: number[] = [];
    let snapshots = 0;
    const event: Event = { id: 4, session: "main", thread: "main", turn: "t1", type: "turn.queued", at: 1, data: { request_id: "x" } };
    const backend = {
      snapshot: async () => (snapshots++, snapshot),
      events: async (_s: string, after: number, _signal: AbortSignal, h: StreamHandlers) => {
        afters.push(after);
        h.onOpen();
        if (afters.length === 1) h.onEvent(event);
        if (afters.length === 3) stop();
        throw new TypeError("connection reset");
      },
    } as unknown as Backend;
    const e = env();
    const store = new Store(backend, () => {}, e);
    const stop = store.start();
    for (let i = 0; i < 10; i++) await settle();
    expect(snapshots).toBe(1);
    expect(afters).toEqual([3, 4, 4]);
    expect(store.getState().turns.t1?.status).toBe("QUEUED");
  });

  it("reconnects at once when woken instead of waiting out the backoff", async () => {
    let calls = 0;
    const backend = {
      snapshot: async () => snapshot,
      events: async () => {
        calls++;
        throw new TypeError("offline");
      },
    } as unknown as Backend;
    const naps: AbortSignal[] = [];
    const e: Env = { ...env(), sleep: (_ms, signal) => new Promise((resolve) => (naps.push(signal), signal.addEventListener("abort", () => resolve()))) };
    const store = new Store(backend, () => {}, e);
    const stop = store.start();
    for (let i = 0; i < 5; i++) await settle();
    expect(calls).toBe(1);
    store.wake();
    for (let i = 0; i < 5; i++) await settle();
    stop();
    expect(calls).toBe(2);
  });

  it("stops instead of looping when an event cannot be folded", async () => {
    let calls = 0;
    const broken: Event = { id: 4, session: "main", thread: "main", turn: null, type: "turn.queued", at: 1, data: {} };
    const backend = {
      snapshot: async () => snapshot,
      events: async (_s: string, _after: number, _signal: AbortSignal, h: StreamHandlers) => {
        calls++;
        h.onOpen();
        h.onEvent(broken);
      },
    } as unknown as Backend;
    const store = new Store(backend, () => {}, env());
    const stop = store.start();
    for (let i = 0; i < 10; i++) await settle();
    stop();
    expect(calls).toBe(1);
    expect(store.getConnection()).toBe("broken");
  });
});

it("makes request ids from random hex, which needs no secure context", () => {
  const a = requestId();
  expect(a).toMatch(/^[0-9a-f]{32}$/);
  expect(requestId()).not.toBe(a);
});
