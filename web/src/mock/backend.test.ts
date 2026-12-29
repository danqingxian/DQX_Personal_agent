import { describe, expect, it } from "vitest";
import { chatRows } from "../state/selectors";
import { Store, type Env } from "../state/store";
import { MockBackend, loadRecordings, scenarioFor } from "./backend";

const recordings = loadRecordings();

// Real timers with no delays: frames keep their order and the tests stay fast.
function setup() {
  let n = 0;
  let clock = 1_000_000;
  const backend = new MockBackend(recordings, { speed: Infinity, latency: 0, now: () => clock });
  const env: Env = {
    now: () => clock / 1000,
    sleep: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 5))),
    requestId: () => `req-${++n}`,
  };
  const store = new Store(backend, () => {}, env);
  return { backend, store, advance: (ms: number) => (clock += ms) };
}

async function settle(times = 30) {
  for (let i = 0; i < times; i++) await new Promise((resolve) => setTimeout(resolve, 1));
}

const texts = (store: Store): [string, string][] =>
  chatRows(store.getState(), "main").map((r) => [r.kind, "text" in r ? r.text : ""]);

describe.skipIf(!recordings.chat)("the mock backend", () => {
  it("picks a recording by keyword", () => {
    expect(["你好", "写长一点", "失败", "重启一下"].map(scenarioFor)).toEqual(["chat", "long", "fail", "restart"]);
  });

  it("answers with the owner's own words, and the sent bubble resolves", async () => {
    const { store } = setup();
    const stop = store.start();
    await settle();
    store.send("早上好");
    await settle();
    stop();
    expect(store.getState().outgoing).toEqual([]);
    expect(texts(store)[0]).toEqual(["user", "早上好"]);
    expect(texts(store).map(([kind]) => kind)).toEqual(["user", "assistant", "foot"]);
  });

  it("makes one Turn when the receipt is lost and the page retries", async () => {
    const { backend, store } = setup();
    const stop = store.start();
    await settle();
    backend.loseNextReceipt();
    store.send("你好");
    await settle();
    stop();
    expect(backend.turnCount()).toBe(1);
    expect(texts(store).filter(([kind]) => kind === "user")).toEqual([["user", "你好"]]);
  });

  it("loses nothing and repeats nothing across a dropped connection", async () => {
    const { backend, store, advance } = setup();
    const stop = store.start();
    await settle();
    store.send("第一句");
    await settle();
    backend.offline(10_000);
    // The server keeps going while the page is cut off.
    backend.fromAnotherDevice("第二句");
    advance(10_001);
    await settle(80);
    stop();
    expect(store.getConnection()).toBe("live");
    expect(texts(store).map(([, text]) => text).filter((t) => t.includes("句"))).toEqual(["第一句", "第二句"]);
    const ids = store.getState().messages.map((m) => m.id);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("answers a group message from the members it names, or else from the default one", async () => {
    const { backend } = setup();
    const said: [string, string][] = [];
    const stop = new AbortController();
    void backend.events("main", 0, stop.signal, {
      onOpen: () => {},
      onDelta: () => {},
      onEvent: (e) => void (e.type === "group.message" && said.push([String(e.data.speaker), String(e.data.text)])),
    });
    await backend.setGroup("main", true, "g", ["dqx", "research", "mail"], "dqx");
    await backend.postGroup("main", "p1", "@research 查一下，@ghost 也看看");
    await settle();
    await backend.postGroup("main", "p2", "大家好");
    await settle();
    stop.abort();
    expect(said.map(([who]) => who)).toEqual(["owner", "research", "owner", "dqx"]);
  });

  it("plays a recorded card with as long to answer as it had when recorded", async () => {
    const { store } = setup();
    const stop = store.start();
    await settle();
    store.send("审批一下");
    await settle(60);
    stop();
    const card = Object.values(store.getState().interactions).find((c) => c.deadline !== null);
    // Recorded a day ahead of the request; the mock clock reads 1,000 s.
    expect(Math.round((card?.deadline ?? 0) - 1_000)).toBe(86_400);
  });
});

