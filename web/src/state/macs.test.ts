import { describe, expect, it } from "vitest";
import type { Backend } from "../api/client";
import { failure, Rejected } from "../api/errors";
import type { Bot, Computer } from "../api/types";
import { kitOf, type KitRole } from "../views/Helpers";
import { anyBound, choiceOf, choicesFor, MacDesk, noRelay, parseComputers, strays, type Call } from "./macs";
import { Store } from "./store";

const mac = (change: Partial<Computer> = {}): Computer => ({
  id: "d-one",
  name: "书房的 Mac",
  online: true,
  paired_at: 1_765_000_000,
  tools: ["shell_run"],
  runners: [{ id: "codex", available: true, hint: "" }],
  ...change,
});

const bot = (change: Partial<Bot> = {}): Bot => ({ name: "dqx", persona: "", model: "deepseek-flash", tools: [], memory: "dqx", hosts: [], harness: "dqx", computer: null, label: null, face: null, ...change });

type Answer = (method: string, path: string, body: unknown) => Promise<unknown>;

/** A desk on a fake server. Request ids count up from r1; the clock is in seconds and moved by hand. */
function deskWith(answer: Answer, clock = { t: 1_000 }) {
  const calls: { method: string; path: string; body: unknown }[] = [];
  let n = 0;
  const call: Call = <T>(method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown): Promise<T> => {
    calls.push({ method, path, body });
    return answer(method, path, body) as Promise<T>;
  };
  return { desk: new MacDesk(call, () => clock.t, () => `r${++n}`), calls };
}

describe("the list of the owner's Macs", () => {
  it("takes what it can of an answer, never more: a Mac that does not say it is online is offline", () => {
    expect(parseComputers({ computers: [mac(), { id: "d-two" }, { name: "没有 id" }, null] })).toEqual([
      mac(),
      { id: "d-two", name: "d-two", online: false, paired_at: 0, tools: [], runners: [] },
    ]);
    for (const odd of ["<!doctype html>", {}, { computers: "none" }, null]) expect(parseComputers(odd)).toBeNull();
  });

  it("is read only when asked, and says it failed when the answer is not a list", async () => {
    for (const fail of [() => Promise.reject(new TypeError("Failed to fetch")), () => Promise.reject(new SyntaxError("Unexpected token '<'")), () => Promise.resolve("<!doctype html>")]) {
      const { desk, calls } = deskWith(fail);
      expect(calls).toEqual([]);
      expect(await desk.load()).toBe(false);
      expect(desk.getState()).toMatchObject({ listing: "failed", read: false });
    }
    const bug = deskWith(() => Promise.reject(new Error("a bug in the page"))).desk;
    await expect(bug.load()).rejects.toThrow("a bug in the page");
    expect(bug.getState().listing).toBe("failed");
  });
});

describe("a pairing link", () => {
  it("is not made up when DQX has no relay: the server's own 503 says so", async () => {
    const refusal = await failure(new Response(JSON.stringify({ error: { code: "link_unavailable", message: "no relay" } }), { status: 503 }));
    expect(noRelay(refusal)).toBe(true);
    expect(noRelay(await failure(new Response("bad gateway", { status: 502 })))).toBe(false);
    const { desk } = deskWith(() => Promise.reject(refusal));
    await desk.pair();
    expect(desk.getState().pairing).toEqual({ phase: "no_relay" });
  });

  it("is one at a time, asked for once per press, for ten minutes at most, then forgotten", async () => {
    const clock = { t: 1_000 };
    const links = ["dqx://pair?v=1&code=AAA", "dqx://pair?v=1&code=BBB"];
    const { desk, calls } = deskWith(async () => ({ uri: links.shift(), expires_at: clock.t + 3_600 }), clock);
    const first = desk.pair();
    void desk.pair();
    await first;
    expect(calls).toEqual([{ method: "POST", path: "/computers/pairing", body: { request_id: "r1" } }]);
    expect(desk.getState().pairing).toEqual({ phase: "shown", uri: "dqx://pair?v=1&code=AAA", until: 1_600, left: 600 });
    // The server voids the old link as soon as it is asked, so the old one leaves the screen first.
    const second = desk.pair();
    expect(desk.getState().pairing).toEqual({ phase: "asking" });
    await second;
    expect(desk.getState().pairing).toMatchObject({ phase: "shown", uri: "dqx://pair?v=1&code=BBB" });
    clock.t = 1_599.5;
    desk.tick();
    expect(desk.getState().pairing).toMatchObject({ phase: "shown", left: 1 });
    clock.t = 1_600;
    desk.tick();
    expect(desk.getState().pairing).toEqual({ phase: "expired" });
  });

  it("is not shown when it arrives after the owner cleared it, or when it is not a pairing link", async () => {
    let answer: (value: unknown) => void = () => undefined;
    const { desk } = deskWith(() => new Promise((resolve) => (answer = resolve)));
    const asked = desk.pair();
    desk.forget();
    answer({ uri: "dqx://pair?v=1&code=LATE", expires_at: 2_000 });
    await asked;
    expect(desk.getState().pairing).toEqual({ phase: "none" });
    const odd = deskWith(async () => ({ uri: "https://example.com/pair", expires_at: 2_000 })).desk;
    await odd.pair();
    expect(odd.getState().pairing).toEqual({ phase: "failed" });
  });
});

describe("revoking a Mac", () => {
  it("an older refresh cannot bring back the Mac after a revoke", async () => {
    let finish: (value: unknown) => void = () => undefined;
    let deleted: () => void = () => undefined;
    const removed = new Promise<void>((resolve) => (deleted = resolve));
    const { desk } = deskWith(async (method) => {
      if (method === "GET") return new Promise((resolve) => (finish = resolve));
      deleted();
      return { computer: "d-one", revoked: true };
    });
    const old = desk.load();
    const revoke = desk.revoke(mac());
    await removed;
    finish({ computers: [mac(), mac({ id: "d-two" })] });
    await Promise.all([old, revoke]);
    expect(desk.getState().computers.map((c) => c.id)).toEqual(["d-two"]);
    expect(desk.getState().revoke?.phase).toBe("done");
  });

  it("believes the list, not a lost answer: gone is revoked", async () => {
    for (const lost of [new TypeError("Failed to fetch"), new Rejected(404, { code: "not_found", message: "" })]) {
      let listed = [mac()];
      const { desk } = deskWith(async (method) => {
        if (method === "GET") return { computers: listed };
        // It landed; only the answer went missing.
        listed = [];
        throw lost;
      });
      await desk.load();
      await desk.revoke(mac());
      expect(desk.getState()).toMatchObject({ computers: [], revoke: { id: "d-one", phase: "done" } });
    }
  });

  it("goes again with the same request id while the list still has the Mac", async () => {
    const sent: unknown[] = [];
    let down = true;
    const { desk } = deskWith(async (method, _path, body) => {
      if (method === "GET") return { computers: [mac()] };
      sent.push(body);
      if (down) throw new TypeError("Failed to fetch");
      return { computer: "d-one", revoked: true };
    });
    await desk.revoke(mac());
    expect(desk.getState().revoke?.phase).toBe("still");
    down = false;
    await desk.revoke(mac());
    expect(sent).toEqual([{ request_id: "r1" }, { request_id: "r1" }]);
    expect(desk.getState()).toMatchObject({ computers: [], revoke: { phase: "done" } });
  });

  it("says it does not know when the list cannot be read either, and settles it on the next read", async () => {
    let reachable = false;
    let listed = [mac()];
    const { desk } = deskWith(async (method) => {
      if (method === "DELETE") {
        listed = [];
        throw new TypeError("Failed to fetch");
      }
      if (!reachable) throw new TypeError("Failed to fetch");
      return { computers: listed };
    });
    await desk.revoke(mac());
    expect(desk.getState().revoke?.phase).toBe("unknown");
    reachable = true;
    await desk.load();
    expect(desk.getState().revoke?.phase).toBe("done");
  });
});

describe("who thinks for a bot", () => {
  it("reads DQX on no computer as unbound, and finds one tied to a Mac no longer listed", () => {
    expect(choiceOf(bot())).toEqual({ harness: "dqx", computer: null });
    expect(anyBound([bot()])).toBe(false);
    const tied = bot({ name: "mail", harness: "codex", computer: "d-gone" });
    expect(anyBound([bot(), tied])).toBe(true);
    expect(strays([bot(), tied, bot({ name: "x", computer: "d-one" })], [mac()])).toEqual([tied]);
    expect(choicesFor([mac()])).toEqual([
      { harness: "dqx", computer: null },
      { harness: "dqx", computer: "d-one" },
      { harness: "codex", computer: "d-one" },
    ]);
  });

  it("sends only who thinks and where, and the bot keeps everything else", async () => {
    const changes: Partial<Bot>[] = [];
    let bots = [bot({ tools: ["recall"], hosts: ["jobs.example.com"] })];
    const backend = {
      bots: () => Promise.resolve({ bots, main: "dqx" }),
      updateBot: (name: string, _: string, change: Partial<Bot>) => {
        changes.push(change);
        bots = bots.map((b) => (b.name === name ? { ...b, ...change } : b));
        return Promise.resolve();
      },
    } as unknown as Backend;
    const store = new Store(backend, () => undefined);
    await store.editBot("dqx", { harness: "dqx", computer: null });
    expect(changes[0]).toEqual({ harness: "dqx", computer: null });
    expect(store.getState().bots[0]).toMatchObject({ tools: ["recall"], hosts: ["jobs.example.com"], harness: "dqx", computer: null });
  });

  it("never carries a computer or a harness into a team file", () => {
    const role = { name: "主笔", task: "写成一页。", harness: "codex", computer: "d-one" } as KitRole;
    const kit = kitOf({ title: "周末", rule: "先列去处。", roles: [role], needs: [], sections: ["note"] }, null);
    expect(JSON.stringify(kit)).not.toMatch(/harness|computer|d-one/);
  });
});
