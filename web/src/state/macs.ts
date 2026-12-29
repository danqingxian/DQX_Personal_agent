import { isTransient, Rejected, Transient, Unauthorized } from "../api/errors";
import type { Bot, Computer } from "../api/types";

// The owner's own Macs (contract 13): the list, a one-time pairing link, and revoking one.
// Nothing here is kept anywhere but in memory, and a pairing link only while the fold is open.

/** Store.call: a refused token has already sent the owner back to the gate when it rejects. */
export type Call = <T>(method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown) => Promise<T>;

/** A pairing code never outlives this on the server, whatever the answer says. */
export const PAIRING_TTL_S = 600;

/** `failed`: not reached, or the answer was not a list; asking again may help. */
export type Listing = "idle" | "loading" | "known" | "failed";

export type Pairing =
  | { phase: "none" }
  | { phase: "asking" }
  /** `until` is when it stops working; `left` the whole seconds to then, as of the last tick. */
  | { phase: "shown"; uri: string; until: number; left: number }
  | { phase: "expired" }
  /** 503 link_unavailable: DQX has no relay set up, so nothing can pair. */
  | { phase: "no_relay" }
  /** No link came back. If the server made one, any older one is void now. */
  | { phase: "failed" };

/**
 * A revoke the owner confirmed. A lost answer is checked against the list: `still` means the list
 * has the computer, `unknown` that the list could not be read either. Both go again with the same
 * request id, so the server revokes once. `refused` is final for that request id.
 */
export interface Revoke {
  id: string;
  name: string;
  request_id: string;
  phase: "sending" | "done" | "still" | "unknown" | "refused";
}

export interface Macs {
  listing: Listing;
  /** A list has been read since the fold opened. Stays true through a refresh, so what depends on it does not blink. */
  read: boolean;
  /** The last list read, kept while a new read runs. */
  computers: Computer[];
  pairing: Pairing;
  revoke: Revoke | null;
}

/** The list in the answer, or null when the answer is not one, such as a proxy's page. A computer with missing fields is shown as not working. */
export function parseComputers(raw: unknown): Computer[] | null {
  const list = typeof raw === "object" && raw !== null ? (raw as { computers?: unknown }).computers : undefined;
  if (!Array.isArray(list)) return null;
  return list.flatMap((entry) => {
    if (typeof entry !== "object" || entry === null) return [];
    const c = entry as Record<string, unknown>;
    if (typeof c.id !== "string" || !c.id) return [];
    const runners = Array.isArray(c.runners) ? c.runners : [];
    return [
      {
        id: c.id,
        name: typeof c.name === "string" && c.name ? c.name : c.id,
        online: c.online === true,
        paired_at: typeof c.paired_at === "number" ? c.paired_at : 0,
        tools: Array.isArray(c.tools) ? c.tools.filter((t): t is string => typeof t === "string") : [],
        runners: runners.flatMap((r: unknown) => {
          const x = (typeof r === "object" && r !== null ? r : {}) as Record<string, unknown>;
          return typeof x.id === "string" ? [{ id: x.id, available: x.available === true, hint: typeof x.hint === "string" ? x.hint : "" }] : [];
        }),
      },
    ];
  });
}

/** The link in the answer, or null when it is not a pairing link. */
export function parsePairing(raw: unknown): { uri: string; expires_at: number } | null {
  if (typeof raw !== "object" || raw === null) return null;
  const { uri, expires_at } = raw as Record<string, unknown>;
  if (typeof uri !== "string" || !uri.startsWith("dqx://pair?") || typeof expires_at !== "number") return null;
  return { uri, expires_at };
}

/** failure() keeps a 5xx's code only in its message, as `503 link_unavailable`. */
export function noRelay(error: unknown): boolean {
  return error instanceof Transient && error.message === "503 link_unavailable";
}

/** Failures this page has words for. Anything else is a bug here: the words are set, then it goes up. */
function expected(error: unknown): boolean {
  return error instanceof Rejected || error instanceof SyntaxError || isTransient(error);
}

/** Holds one fold's worth: made when the owner opens 我的 Mac, dropped when it closes. */
export class MacDesk {
  private state: Macs = { listing: "idle", read: false, computers: [], pairing: { phase: "none" }, revoke: null };
  private reading: Promise<boolean> | null = null;
  /** Bumped by every new link and every forget, so an answer that comes back late is not shown. */
  private asked = 0;
  private readonly listeners = new Set<() => void>();

  constructor(
    private readonly call: Call,
    /** Seconds. */
    private readonly now: () => number,
    private readonly requestId: () => string,
  ) {}

  getState = (): Macs => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  /** Reads the list. True when it was read. A read already on its way is not asked twice. */
  load(): Promise<boolean> {
    this.reading ??= this.read().finally(() => {
      this.reading = null;
    });
    return this.reading;
  }

  /** Asks for a new one-time link. The server voids the old one as soon as it gets this, so the old one leaves the screen first. */
  async pair(): Promise<void> {
    if (this.state.pairing.phase === "asking") return;
    const mine = ++this.asked;
    this.set({ pairing: { phase: "asking" } });
    try {
      const link = parsePairing(await this.call<unknown>("POST", "/computers/pairing", { request_id: this.requestId() }));
      if (mine !== this.asked) return;
      if (!link) return this.set({ pairing: { phase: "failed" } });
      const until = Math.min(link.expires_at, this.now() + PAIRING_TTL_S);
      const left = Math.ceil(until - this.now());
      this.set({ pairing: left > 0 ? { phase: "shown", uri: link.uri, until, left } : { phase: "expired" } });
    } catch (error) {
      if (mine !== this.asked) return;
      this.set({ pairing: { phase: error instanceof Unauthorized ? "none" : noRelay(error) ? "no_relay" : "failed" } });
      if (!expected(error)) throw error;
    }
  }

  /** Counts a shown link down, and forgets it once it has run out. The page calls it every second while one is shown. */
  tick(): void {
    const pairing = this.state.pairing;
    if (pairing.phase !== "shown") return;
    const left = Math.ceil(pairing.until - this.now());
    if (left <= 0) this.set({ pairing: { phase: "expired" } });
    else if (left !== pairing.left) this.set({ pairing: { ...pairing, left } });
  }

  /** Forgets the link: 清除, or the fold closing. One still on its way is not shown either. */
  forget(): void {
    this.asked++;
    this.set({ pairing: { phase: "none" } });
  }

  /** Revokes a computer the owner confirmed. A lost answer is checked against the list before anything is said. */
  async revoke(computer: Computer): Promise<void> {
    const last = this.state.revoke;
    if (last?.phase === "sending") return;
    const again = last !== null && last.id === computer.id && (last.phase === "still" || last.phase === "unknown");
    const request_id = again ? last.request_id : this.requestId();
    const say = (phase: Revoke["phase"]) => this.set({ revoke: { id: computer.id, name: computer.name, request_id, phase } });
    say("sending");
    try {
      await this.call("DELETE", `/computers/${encodeURIComponent(computer.id)}`, { request_id });
      // A refresh requested before the revoke can still include this device.
      await this.reading?.catch(() => false);
      this.set({ computers: this.state.computers.filter((c) => c.id !== computer.id) });
      say("done");
    } catch (error) {
      if (error instanceof Unauthorized) return this.set({ revoke: null });
      // 404 is gone already (the Mac may have disconnected itself); the list says so as well.
      if (error instanceof Rejected && error.status !== 404) return say("refused");
      // A read that began before the revoke landed would show the computer still there.
      await this.reading?.catch(() => false);
      if (!(await this.load())) say("unknown");
      else say(this.state.computers.some((c) => c.id === computer.id) ? "still" : "done");
      if (!expected(error)) throw error;
    }
  }

  private async read(): Promise<boolean> {
    this.set({ listing: "loading" });
    try {
      const computers = parseComputers(await this.call<unknown>("GET", "/computers"));
      this.set(computers ? { listing: "known", read: true, computers } : { listing: "failed" });
      // A revoke left unknown is settled by the next list that could be read.
      const revoke = this.state.revoke;
      if (computers && revoke?.phase === "unknown") this.set({ revoke: { ...revoke, phase: computers.some((c) => c.id === revoke.id) ? "still" : "done" } });
      return computers !== null;
    } catch (error) {
      this.set({ listing: "failed" });
      if (!expected(error)) throw error;
      return false;
    }
  }

  private set(change: Partial<Macs>): void {
    this.state = { ...this.state, ...change };
    for (const listener of [...this.listeners]) listener();
  }
}

// ---- who thinks for a bot, and on which computer ------------------------------------------------

/** The two fields the page sends to change it, and nothing else. */
export interface Choice {
  harness: "dqx" | "codex";
  computer: string | null;
}

export function choiceOf(bot: Bot): Choice {
  return { harness: bot.harness, computer: bot.computer };
}

export function sameChoice(a: Choice, b: Choice): boolean {
  return a.harness === b.harness && a.computer === b.computer;
}

/** DQX as before, then for each listed computer: DQX using its tools, or Codex on it. */
export function choicesFor(computers: Computer[]): Choice[] {
  return [
    { harness: "dqx", computer: null },
    ...computers.flatMap((c): Choice[] => [
      { harness: "dqx", computer: c.id },
      { harness: "codex", computer: c.id },
    ]),
  ];
}

/** Whether any bot is tied to a computer, so the choice is worth showing even with none listed. */
export function anyBound(bots: Bot[]): boolean {
  return bots.some((b) => b.computer !== null);
}

/** Bots tied to a computer that is not in the list: revoked, most likely. Choosing DQX again unties them. */
export function strays(bots: Bot[], computers: Computer[]): Bot[] {
  return bots.filter((b) => b.computer !== null && !computers.some((c) => c.id === b.computer));
}

/**
 * Codex on a computer, as its last report said. `ready` means the program was found there, not that it is logged in: the page
 * never assumes more than this.
 */
export function codexOn(computer: Computer): { ready: boolean; hint: string; reported: boolean } {
  const runner = computer.runners.find((r) => r.id === "codex");
  return { ready: runner?.available === true, hint: runner?.hint ?? "", reported: runner !== undefined };
}
