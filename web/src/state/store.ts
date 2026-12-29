import { useSyncExternalStore } from "react";
import type { Backend } from "../api/client";
import { isTransient, Rejected, Unauthorized } from "../api/errors";
import type { Answer, Bot, BrowserInput, BrowserView, Erased, Erasure, Event, Interaction, Item, ItemAction, Reaction, Memory, Usage, WakeKind } from "../api/types";
import { CAST, learn, withRoster } from "../crew";
import { TaskStore, type Tasks } from "./tasks";
import { botOfDm } from "./conversations";
import { empty, GROUP, reduce, type Action, type Command, type State } from "./reducer";

const REJECTIONS: Record<string, string> = {
  interaction_already_answered: "已经处理过了，可能在另一台设备上，或已过期。等页面同步。",
  turn_closed: "这件事已经结束了。",
  item_conflict: "事项刚被改过，已更新。看一眼再决定。",
  feedback_conflict: "这条已经反馈过了。",
  not_found: "找不到了，可能已被清理。",
  wake_conflict: "这条已经结束，或已归到某个事项里，没有再停一次。重新载入可看到最新情况。",
};

/** Words for a refusal. Where the server's reason has no better phrasing, its own message is shown as text. */
export function explainRejection(error: Rejected): string {
  return REJECTIONS[error.error.code] ?? (error.error.message || `被拒绝（${error.status}）`);
}

/** `broken` means this page hit something it cannot handle; reloading is the way out. */
export type Connection = "connecting" | "live" | "offline" | "broken";

/** Time and randomness come in from outside so tests can drive them. */
export interface Env {
  now(): number;
  sleep(ms: number, signal: AbortSignal): Promise<void>;
  requestId(): string;
}

export const browserEnv: Env = {
  now: () => Date.now() / 1000,
  sleep: (ms, signal) =>
    new Promise((resolve) => {
      const timer = setTimeout(resolve, ms);
      signal.addEventListener("abort", () => (clearTimeout(timer), resolve()), { once: true });
    }),
  requestId,
};

/** `crypto.randomUUID` exists only in secure contexts; a phone on plain HTTP still needs request ids. */
export function requestId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Events that close a Turn. */
const ENDED = new Set(["turn.succeeded", "turn.failed", "turn.cancelled"]);

// Retries of one command: about 15 s in all, then the message is marked unsent.
const SEND_DELAYS = [500, 1_000, 2_000, 4_000, 8_000];
const RECONNECT_MAX_MS = 15_000;

export class Store {
  private state: State = empty;
  /** Cards whose change is on its way, so a second click sends nothing. */
  private revising = new Set<string>();
  private connection: Connection = "connecting";
  private readonly listeners = new Set<() => void>();
  private nap: AbortController | null = null;
  readonly tasks: TaskStore;

  constructor(
    private readonly backend: Backend,
    private readonly onUnauthorized: () => void,
    private readonly env: Env = browserEnv,
    readonly session = "main",
  ) {
    this.tasks = new TaskStore(backend, env, onUnauthorized);
  }

  getState = (): State => this.state;
  getConnection = (): Connection => this.connection;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  dispatch(action: Action): void {
    const bots = this.state.bots;
    this.state = reduce(this.state, action);
    if (this.state.bots !== bots) learn(this.state.bots);
    this.emit();
  }

  /** Loads the snapshot, then follows the event stream until stopped, reconnecting from the cursor. */
  start(): () => void {
    const stop = new AbortController();
    this.follow(stop.signal).catch((error: unknown) => console.error("DQX: stopped following events", error));
    return () => stop.abort();
  }

  /** Reconnects now instead of waiting out the backoff, such as when the network comes back. */
  wake(): void {
    this.tasks.wake();
    this.nap?.abort();
  }

  /** Sends a message to a thread. The page shows it as sending until turn.queued arrives. */
  send(text: string, thread = "main"): void {
    const request_id = this.env.requestId();
    this.dispatch({ type: "send", request_id, thread, text, at: this.env.now() });
    void this.deliver(request_id, thread, text);
  }

  /** Sends an unsent message again with its original request id, so the server keeps at most one Turn. */
  resend(request_id: string): void {
    const outgoing = this.state.outgoing.find((o) => o.request_id === request_id);
    if (!outgoing) return;
    this.dispatch({ type: "resend", request_id });
    void this.deliver(request_id, outgoing.thread, outgoing.text);
  }

  /** Answers a card. Clicking twice, or answering differently while the first is in flight, does nothing. */
  respond(card: Interaction, answer: Answer): void {
    void this.command(`respond:${card.id}`, JSON.stringify(answer), (id) => this.backend.respond(card.id, id, answer));
  }

  /** Asks the server to stop a Turn. The Turn is stopped when turn.cancelled arrives, not before. */
  stop(turn: string): void {
    void this.command(`cancel:${turn}`, "cancel", (id) => this.backend.cancel(turn, id));
  }

  /** Pause, resume or close an item as of the revision the owner is looking at. */
  itemAction(item: Item, action: ItemAction, outcome?: "done" | "dropped"): void {
    const payload = `${action}:${outcome ?? ""}:${item.revision}`;
    void this.command(
      `item:${item.id}`,
      payload,
      async (id) => {
        this.dispatch({ type: "item", item: await this.backend.itemAction(item.id, action, id, item.revision, outcome) });
      },
      async (error) => {
        // A stale revision: show what the item is now, then the owner decides again.
        if (error.error.code === "item_conflict") this.dispatch({ type: "item", item: await this.backend.getItem(item.id) });
      },
    );
  }

  /** Move a reply item's deadline as of the revision the owner is looking at. `deadline` carries its UTC offset. */
  reschedule(item: Item, deadline: string): void {
    void this.command(
      `item:${item.id}`,
      `reschedule:${deadline}:${item.revision}`,
      async (id) => {
        this.dispatch({ type: "item", item: await this.backend.reschedule(item.id, id, item.revision, deadline) });
      },
      async (error) => {
        if (error.error.code === "item_conflict") this.dispatch({ type: "item", item: await this.backend.getItem(item.id) });
      },
    );
  }

  /**
   * Stops an independent timer or watch. The 200 receipt means it has stopped, so it goes at once;
   * timer.cancelled or watch.ended removes it too. A lost receipt is retried with the same request id.
   */
  stopWake(kind: WakeKind, id: string): void {
    void this.command(
      `wake:${id}`,
      kind,
      async (request_id) => {
        const receipt = await this.backend.stopWake(this.session, id, kind, request_id);
        this.dispatch({ type: "wake_stopped", id: receipt.id || id, kind: receipt.kind === "watch" || receipt.kind === "timer" ? receipt.kind : kind });
      },
    );
  }

  /**
   * "Change this": the action on the card does not happen, and the bot hears what to change.
   * The contract has no edit for an approval, so this is the message plus a refusal, in that
   * order: a refusal that arrives first lets the Turn end without reading the message.
   * False when the message did not get through; the card is then left as it was.
   */
  async revise(card: Interaction, text: string): Promise<boolean> {
    const thread = this.state.turns[card.turn]?.thread;
    if (!thread || this.revising.has(card.id) || this.state.commands[`respond:${card.id}`]) return true;
    this.revising.add(card.id);
    try {
      const request_id = this.env.requestId();
      this.dispatch({ type: "send", request_id, thread, text, at: this.env.now() });
      await this.deliver(request_id, thread, text);
      if (this.state.outgoing.some((o) => o.request_id === request_id && o.failed)) return false;
      this.respond(card, { decision: "deny" });
      return true;
    } finally {
      this.revising.delete(card.id);
    }
  }

  /** Re-reads the bot directory after an install changed it, and tells DQX who it can now hand work to. */
  async rosterChanged(): Promise<void> {
    await this.staff(async () => {});
  }

  /** Adds bots from the cast that are missing. */
  async hire(names: string[]): Promise<void> {
    await this.staff(async (bots, lead) => {
      for (const m of CAST) {
        if (!names.includes(m.name) || bots.some((b) => b.name === m.name)) continue;
        const tools = m.tools.filter((t) => lead.tools.includes(t));
        await this.backend.createBot(this.env.requestId(), { name: m.name, persona: m.persona, model: lead.model, tools, memory: m.name, hosts: [], harness: "dqx", computer: null, label: null, face: null });
      }
    });
  }

  /** A name for a new bot on the server, which takes latin only. The owner never has to see it. */
  newBotName(): string {
    return `bot-${this.env.requestId().replace(/[^a-z0-9]/g, "").slice(0, 8)}`;
  }

  /** Makes a bot of the owner's own. The same name again finishes what an earlier try began. */
  async makeBot(name: string, bot: Pick<Bot, "persona" | "model" | "tools" | "hosts" | "face">): Promise<void> {
    await this.staff(async (bots) => {
      if (bots.some((b) => b.name === name)) await this.backend.updateBot(name, this.env.requestId(), bot);
      else await this.backend.createBot(this.env.requestId(), { ...bot, name, memory: name, harness: "dqx", computer: null, label: null });
    });
  }

  async editBot(name: string, change: Partial<Pick<Bot, "persona" | "model" | "tools" | "hosts" | "face" | "harness" | "computer">>): Promise<void> {
    await this.staff(() => this.backend.updateBot(name, this.env.requestId(), change));
  }

  async deleteBot(name: string): Promise<void> {
    await this.staff(() => this.backend.deleteBot(name, this.env.requestId()));
  }

  /**
   * Changes the bot directory, then tells the main bot who it can hand work to: the server gives
   * it the delegate tool but not the names. Reads the directory on both sides of the change, so
   * running a change again after a failure only does what is left.
   */
  private async staff(change: (bots: Bot[], lead: Bot) => Promise<void>): Promise<void> {
    await this.ask(async () => {
      const read = async () => {
        const { bots, main } = await this.backend.bots();
        const lead = bots.find((b) => b.name === main);
        if (!lead) throw new Error("the bot directory has no main bot");
        return { bots, lead };
      };
      const before = await read();
      await change(before.bots, before.lead);
      const { bots, lead } = await read();
      const persona = withRoster(lead.persona, bots.filter((b) => b !== lead));
      if (persona !== lead.persona) await this.backend.updateBot(lead.name, this.env.requestId(), { persona });
      this.dispatch({ type: "bots", bots: (await this.backend.bots()).bots });
    });
  }

  /** Starts the group, or changes who is in it. Earlier messages stay. */
  async setGroup(members: string[], lead: string): Promise<void> {
    await this.ask(async () => void (await this.backend.setGroup(this.session, this.state.group === null, this.env.requestId(), members, lead)));
  }

  browserView = (handoff: string): Promise<BrowserView> => this.ask(() => this.backend.browserView(handoff));

  /** Not retried: the picture that follows shows whether it took. */
  browserInput(handoff: string, input: BrowserInput): Promise<void> {
    return this.ask(() => this.backend.browserInput(handoff, this.env.requestId(), input));
  }

  /** Reads what one Turn did from the event log, from just before its first message until it ended. */
  async trace(turn: string, from: number, onEvent: (event: Event) => void, signal: AbortSignal): Promise<void> {
    const stop = new AbortController();
    const both = AbortSignal.any([signal, stop.signal]);
    try {
      await this.backend.events(this.session, Math.max(0, from), both, {
        onOpen: () => undefined,
        onDelta: () => undefined,
        onEvent: (event) => {
          if (stop.signal.aborted) return;
          onEvent(event);
          if (event.turn === turn && ENDED.has(event.type)) stop.abort();
        },
      });
    } catch (error) {
      if (!both.aborted) throw error;
    }
    if (!both.aborted) throw new TypeError("the event stream ended early");
  }

  memories = (bot?: string): Promise<Memory[]> => this.ask(() => this.backend.memories(bot));
  /** The models the server holds a key for, the default first. */
  models = async (): Promise<string[]> => (await this.backend.bots()).models ?? [];
  now = () => this.env.now();
  /** One call to a page tool. Writes carry their own `request_id`. */
  call = <T,>(method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown): Promise<T> => this.ask(() => this.backend.call<T>(method, path, body));
  usage = (): Promise<Usage> => this.ask(() => this.backend.usage());

  editMemory(id: string, text: string): Promise<void> {
    return this.ask(() => this.backend.editMemory(id, this.env.requestId(), text));
  }

  deleteMemory(id: string): Promise<void> {
    return this.ask(() => this.backend.deleteMemory(id, this.env.requestId()));
  }

  erasure(id: string): Promise<Erasure> {
    return this.ask(() => this.backend.erasure(id));
  }

  eraseMemory(id: string, also: string[]): Promise<Erased> {
    return this.ask(() => this.backend.eraseMemory(id, this.env.requestId(), also));
  }

  /** Runs a resource request; a token that stopped working sends the owner back to the gate. */
  private async ask<T>(call: () => Promise<T>): Promise<T> {
    try {
      return await call();
    } catch (error) {
      if (error instanceof Unauthorized) this.onUnauthorized();
      throw error;
    }
  }

  react(notification: string, reaction: Reaction): void {
    void this.command(`feedback:${notification}`, reaction, (id) => this.backend.feedback(notification, id, reaction));
  }

  private async command(
    key: string,
    payload: string,
    call: (request_id: string) => Promise<unknown>,
    afterRejected?: (error: Rejected) => Promise<void>,
  ): Promise<void> {
    const known = this.state.commands[key];
    // Checked here, not only by disabling buttons: a second click can arrive before the page redraws.
    // An item refusal (item_conflict) refreshes the item, so the owner may decide again against the new
    // revision. Other refusals (already answered, feedback recorded) stay final.
    const retry = known?.phase === "failed" || (known?.phase === "conflict" && key.startsWith("item:"));
    if (known && !retry) return;
    const request_id = known && known.payload === payload ? known.request_id : this.env.requestId();
    const at = (phase: Command["phase"], message?: string): Action => ({
      type: "command",
      command: { key, request_id, payload, phase, ...(message ? { message } : {}) },
    });
    this.dispatch(at("sending"));
    const never = new AbortController().signal;
    for (let attempt = 0; ; attempt++) {
      try {
        await call(request_id);
        // An event may already have settled the command (the item moved on, the card closed).
        if (this.state.commands[key]?.request_id === request_id) this.dispatch(at("accepted"));
        return;
      } catch (error) {
        if (error instanceof Unauthorized) return this.onUnauthorized();
        if (error instanceof Rejected) {
          this.dispatch(at("conflict", explainRejection(error)));
          await afterRejected?.(error).catch(() => undefined);
          return;
        }
        const delay = SEND_DELAYS[attempt];
        if (!isTransient(error) || delay === undefined) {
          this.dispatch(at("failed", "没发出去。网络恢复后可以重试，不会重复执行。"));
          return;
        }
        await this.env.sleep(delay, never);
      }
    }
  }

  private async deliver(request_id: string, thread: string, text: string): Promise<void> {
    const never = new AbortController().signal;
    for (let attempt = 0; ; attempt++) {
      try {
        if (thread === GROUP) {
          await this.backend.postGroup(this.session, request_id, text);
          this.dispatch({ type: "sent", request_id });
        } else {
          // A helper's own chat is bound to it before the first message, or the server gives it to the main bot.
          const bot = botOfDm(thread);
          if (bot && !this.state.threads[thread]) this.dispatch({ type: "bound", thread: await this.backend.assign(this.session, thread, `${request_id}:bind`, bot) });
          await this.backend.submit(this.session, thread, request_id, text);
        }
        return;
      } catch (error) {
        if (error instanceof Unauthorized) return this.onUnauthorized();
        const delay = SEND_DELAYS[attempt];
        if (!isTransient(error) || delay === undefined) {
          this.dispatch({ type: "send_failed", request_id });
          return;
        }
        await this.env.sleep(delay, never);
      }
    }
  }

  private async follow(signal: AbortSignal): Promise<void> {
    let loaded = false;
    let attempt = 0;
    while (!signal.aborted) {
      try {
        if (!loaded) {
          const snapshot = await this.backend.snapshot(this.session);
          // A stopped follower (React's StrictMode starts effects twice) must not overwrite newer state.
          if (signal.aborted) return;
          this.dispatch({ type: "snapshot", snapshot });
          loaded = true;
        }
        await this.backend.events(this.session, this.state.cursor, signal, {
          onOpen: () => {
            attempt = 0;
            this.dispatch({ type: "reconnected" });
            this.setConnection("live");
          },
          onEvent: (event) => this.dispatch({ type: "event", event }),
          onDelta: (delta) => this.dispatch({ type: "delta", delta }),
        });
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof Unauthorized) return this.onUnauthorized();
        if (!isTransient(error)) {
          this.setConnection("broken");
          throw error;
        }
      }
      if (signal.aborted) return;
      this.setConnection("offline");
      this.nap = new AbortController();
      await this.env.sleep(Math.min(1_000 * 2 ** attempt++, RECONNECT_MAX_MS), AbortSignal.any([signal, this.nap.signal]));
      this.nap = null;
      this.setConnection("connecting");
    }
  }

  private setConnection(connection: Connection): void {
    if (this.connection === connection) return;
    this.connection = connection;
    this.emit();
  }

  private emit(): void {
    for (const listener of this.listeners) listener();
  }
}

export function useStoreState<T>(store: Store, select: (state: State) => T): T {
  return useSyncExternalStore(store.subscribe, () => select(store.getState()));
}

export function useConnection(store: Store): Connection {
  return useSyncExternalStore(store.subscribe, store.getConnection);
}

export function useTasks(store: Store): Tasks {
  return useSyncExternalStore(store.tasks.subscribe, store.tasks.getState);
}
