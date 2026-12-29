import type { Backend } from "../api/client";
import type { StreamHandlers } from "../api/stream";
import type { Edition, NewTask, StoredFile, Task, TaskAction } from "../api/pages";
import { MockTasks } from "./tasks";
import { Rejected, Transient } from "../api/errors";
import type { Answer, Bot, BrowserView, CommandReceipt, Delta, Erased, Erasure, Event, Group, Item, ItemAction, Memory, Snapshot, SubmitReceipt, Thread, Usage, WakeKind, WakeStopReceipt } from "../api/types";
import { empty, reduce, type State } from "../state/reducer";
import { tools } from "./tools";

/** What `scripts/dev.py record` writes. */
export interface Recording {
  scenario: string;
  snapshot_start: Snapshot;
  frames: { t_ms: number; kind: "event" | "delta"; data: Event | Delta }[];
  commands: { t_ms: number; path: string; body: Record<string, unknown>; response: unknown }[];
  checkpoints: Snapshot[];
  snapshot_end: Snapshot;
}

/** Which recording answers a message. Each names what happens in it. */
export function scenarioFor(input: string): string {
  if (input.includes("帮我准备")) return "team";
  if (input.includes("失败")) return "fail";
  if (input.includes("重启")) return "restart";
  if (input.includes("长")) return "long";
  if (input.includes("核实")) return "unknown";
  if (input.includes("拒绝")) return "denial";
  if (input.includes("审批")) return "approval";
  if (input.includes("工具")) return "tools";
  return "chat";
}

interface Listener {
  handlers: StreamHandlers;
  drop(error: unknown): void;
}

export interface MockOptions {
  /** Replay speed; Infinity plays every frame at once. */
  speed?: number;
  /** Round-trip time of every request, in milliseconds. */
  latency?: number;
  now?: () => number;
}

/**
 * Replays recordings of the real backend behind the same interface the page
 * uses. The server side keeps its state with the page's own reducer, which the
 * consistency test proves equal to the real snapshot. Failures that cannot be
 * recorded (a dropped connection, a lost receipt) are simulated here.
 */
export class MockBackend implements Backend {
  private server: State;
  private lastId: number;
  private readonly log: Event[] = [];
  private readonly listeners = new Set<Listener>();
  private readonly taskListeners = new Set<Listener>();
  private readonly desk = new MockTasks(() => {
    for (const { handlers } of [...this.taskListeners]) handlers.onEvent({ id: 0, session: "pages", thread: "main", turn: null, type: "item.updated", at: 0, data: {} });
  });
  private readonly receipts = new Map<string, SubmitReceipt>();
  private readonly answers = new Map<string, { receipt: CommandReceipt }>();
  private readonly cards = new Map<string, { command: Recording["commands"][number]; turn: string; used: boolean; play(answer: string): void }>();
  private elsewhere = 0;
  private group: Group | null = null;
  private remembered: Memory[] = ["不吃香菜", "开会尽量排在下午"].map((text, i) => ({
    id: `m${i}`, bot: "dqx", kind: "preference", text, source: { origin: "owner" }, status: "active", created_at: i, updated_at: i,
  }));
  private offlineUntil = 0;
  private lostReceipts = 0;
  private replays = 0;
  private readonly speed: number;
  private readonly latency: number;
  private readonly now: () => number;

  constructor(
    private readonly recordings: Record<string, Recording>,
    options: MockOptions = {},
  ) {
    this.speed = options.speed ?? 1;
    this.latency = options.latency ?? 30;
    this.now = options.now ?? Date.now;
    const start = this.recording("chat").snapshot_start;
    this.server = reduce(empty, { type: "snapshot", snapshot: start });
    this.lastId = start.cursor;
  }

  async snapshot(): Promise<Snapshot> {
    await this.network();
    const s = this.server;
    return structuredClone({
      cursor: s.cursor,
      messages: s.messages.map((m) => ({ ...m, at: s.said[m.id] ?? this.now() / 1000 })),
      turns: Object.values(s.turns),
      interactions: Object.values(s.interactions),
      tool_runs: Object.values(s.toolRuns),
      refused: Object.entries(s.closed).flatMap(([key, how]) => {
        const [turn = "", call_id = ""] = key.split(":");
        return how === "deny" || how === "expired" ? [{ turn, call_id, how }] : [];
      }),
      items: Object.values(s.items),
      notifications: Object.values(s.notifications),
      timers: Object.values(s.timers),
      watches: Object.values(s.watches),
      bots: s.bots,
      threads: Object.values(s.threads),
      group: s.group,
      timeline: s.timeline,
      compactions: s.compactions,
    });
  }

  async events(session: string, after: number, signal: AbortSignal, handlers: StreamHandlers): Promise<void> {
    await this.network();
    handlers.onOpen();
    const listeners = session === "pages" ? this.taskListeners : this.listeners;
    if (session !== "pages") for (const event of this.log) if (event.id > after) handlers.onEvent(event);
    // A reader may have seen enough already.
    if (signal.aborted) return;
    return new Promise((resolve, reject) => {
      const done = () => {
        listeners.delete(listener);
        signal.removeEventListener("abort", stop);
      };
      const stop = () => (done(), resolve());
      const listener: Listener = { handlers, drop: (error) => (done(), reject(error)) };
      listeners.add(listener);
      signal.addEventListener("abort", stop, { once: true });
    });
  }

  /**
   * Answers a card the way the recording did. The recording holds one answer per card, so a
   * different one is refused out loud instead of inventing events the real backend never sent.
   */
  async respond(interaction: string, request_id: string, answer: Answer): Promise<CommandReceipt> {
    await this.network();
    const known = this.answers.get(request_id);
    if (known) return this.receipt(known.receipt);
    const slot = this.cards.get(interaction);
    if (this.elsewhere > 0 || !slot || slot.used) {
      this.elsewhere = Math.max(0, this.elsewhere - 1);
      throw new Rejected(409, { code: "interaction_already_answered", message: "mock: already answered" });
    }
    const recorded = slot.command.body.answer as Answer;
    if (recorded.decision !== answer.decision) {
      throw new Rejected(409, {
        code: "mock_unrecorded",
        message: `mock: the recording answered ${recorded.decision}, not ${answer.decision}; record that path to replay it`,
      });
    }
    slot.used = true;
    const receipt: CommandReceipt = { session: "main", turn: slot.turn, kind: "answer", request_id };
    this.answers.set(request_id, { receipt });
    slot.play(request_id);
    return this.receipt(receipt);
  }

  async cancel(): Promise<CommandReceipt> {
    await this.network();
    throw new Rejected(409, { code: "mock_unrecorded", message: "mock: no recording of a stop" });
  }

  async getItem(id: string): Promise<Item> {
    await this.network();
    const item = this.server.items[id];
    if (!item) throw new Rejected(404, { code: "not_found", message: "mock: no such item" });
    return structuredClone(item);
  }

  /** As the server does: the change applies only to the revision the page saw, and comes back as item.updated. */
  async itemAction(id: string, action: ItemAction, _request_id: string, revision: number, outcome?: "done" | "dropped"): Promise<Item> {
    await this.network();
    const item = this.server.items[id];
    if (!item) throw new Rejected(404, { code: "not_found", message: "mock: no such item" });
    if (item.revision !== revision) throw new Rejected(409, { code: "item_conflict", message: "这件事刚有了变化。" });
    const status = action === "pause" ? "paused" : action === "resume" ? "open" : (outcome ?? "done");
    const next: Item = { ...item, status, revision: item.revision + 1, updated_at: this.now() / 1000 };
    this.emitEvent({ id: 0, session: item.session, thread: item.thread, turn: null, type: "item.updated", at: 0, data: { ...next } });
    return structuredClone(next);
  }

  async reschedule(id: string): Promise<Item> {
    await this.network();
    throw new Rejected(404, { code: "not_found", message: `mock: no recording of rescheduling ${id}` });
  }

  /** As the server does: an independent timer or watch ends for good, and says so with an event. */
  async stopWake(session: string, id: string, kind: WakeKind): Promise<WakeStopReceipt> {
    await this.network();
    const known = kind === "timer" ? this.server.timers[id] : this.server.watches[id];
    if (!known || known.item !== null) throw new Rejected(409, { code: "wake_conflict", message: "已经停了。" });
    this.emitEvent({ id: 0, session, thread: known.thread, turn: null, type: kind === "timer" ? "timer.cancelled" : "watch.ended", at: 0, data: { id } });
    return { id, kind };
  }

  async feedback(): Promise<void> {
    await this.network();
    throw new Rejected(404, { code: "not_found", message: "mock: no recording of feedback" });
  }

  async bots(): Promise<{ bots: Bot[]; main: string; models: string[] }> {
    await this.network();
    return structuredClone({ bots: this.server.bots, main: this.server.bots[0]?.name ?? "dqx", models: ["deepseek-flash", "gpt-6.3-astra"] });
  }

  async createBot(_request_id: string, bot: Bot): Promise<void> {
    await this.network();
    this.server = reduce(this.server, { type: "bots", bots: [...this.server.bots, bot] });
  }

  async updateBot(name: string, _request_id: string, change: Partial<Bot>): Promise<void> {
    await this.network();
    this.server = reduce(this.server, { type: "bots", bots: this.server.bots.map((b) => (b.name === name ? { ...b, ...change } : b)) });
  }

  async deleteBot(name: string): Promise<void> {
    await this.network();
    if (this.server.bots[0]?.name === name || Object.values(this.server.threads).some((t) => t.bot === name)) {
      throw new Rejected(409, { code: "conflict", message: "mock: still in use" });
    }
    this.server = reduce(this.server, { type: "bots", bots: this.server.bots.filter((b) => b.name !== name) });
  }

  async setGroup(session: string, _create: boolean, _request_id: string, members: string[], lead: string): Promise<Group> {
    await this.network();
    const group: Group = { session, members, default: lead };
    this.group = group;
    this.say("group.updated", { group });
    return group;
  }

  /**
   * The owner's line, then one short answer from whoever it reaches, picked as dqx/app/groups.py
   * picks them: the members named with @name, or the default one. No recording holds real answers.
   */
  async postGroup(_session: string, _request_id: string, input: string): Promise<void> {
    await this.network();
    this.say("group.message", { id: `g${this.lastId + 1}`, speaker: "owner", text: input, hop: 0, tainted: false });
    const group = this.group;
    if (!group) return;
    const named = [...input.matchAll(/(?<![a-zA-Z0-9_.])@([a-z][a-z0-9-]*)/g)].map((m) => m[1]);
    const targets = group.members.filter((m) => named.includes(m));
    for (const bot of targets.length ? targets : [group.default]) {
      setTimeout(() => this.say("group.message", { id: `g${this.lastId + 1}`, speaker: bot, text: "收到。", hop: 1, tainted: false }), this.latency);
    }
  }

  async browserView(): Promise<BrowserView> {
    await this.network();
    throw new Rejected(409, { code: "interaction_already_answered", message: "mock: no browser is held" });
  }

  async browserInput(): Promise<void> {
    await this.browserView();
  }

  private say(type: string, data: Record<string, unknown>): void {
    this.emitEvent({ id: 0, session: "main", thread: "main", turn: null, type, at: 0, data });
  }

  async memories(bot = "dqx"): Promise<Memory[]> {
    await this.network();
    return structuredClone(this.remembered.filter((m) => m.bot === bot));
  }

  async editMemory(id: string, _request_id: string, text: string): Promise<void> {
    await this.network();
    this.remembered = this.remembered.map((m) => (m.id === id ? { ...m, text } : m));
  }

  async deleteMemory(id: string): Promise<void> {
    await this.network();
    this.remembered = this.remembered.filter((m) => m.id !== id);
  }

  async erasure(id: string): Promise<Erasure> {
    await this.network();
    const text = this.remembered.find((m) => m.id === id)?.text ?? "";
    return {
      memories: [text],
      messages: [{ turn: "said", at: 0, role: "user", text: `记一下，${text}` }],
      mentions: [{ turn: "later", at: 0, role: "assistant", text: `订位时提过了：${text}。` }],
      files: [],
    };
  }

  async eraseMemory(id: string): Promise<Erased> {
    await this.deleteMemory(id);
    return { memories: 1, records: 4, left: { tables: [], files: [] } };
  }

  async usage(): Promise<Usage> {
    await this.network();
    return { day: new Date(this.now()).toISOString().slice(0, 10), calls: 12, cost_usd: 0.04, limit_usd: 2 };
  }

  private readonly rules = { quiet_start: 23, quiet_end: 8, limit: 5, lead: 60 };

  async call<T>(method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown): Promise<T> {
    await this.network();
    if (method === "GET" && path === "/computers") return { computers: [] } as T;
    // Like a server with no relay: nothing can pair, so nothing is listed to revoke.
    if (path === "/notifications/rules") {
      Object.assign(this.rules, (body as { rules?: object } | undefined)?.rules);
      return { rules: { ...this.rules }, timezone: "Asia/Shanghai", sources: [{ source: "watch:deals", title: "打折信息", effect: "digest" }] } as T;
    }
    if (path === "/devices") return { devices: [{ id: "d1", name: "我的手机", created_at: 1_790_000_000, seen_at: 1_790_000_600, push: true, current: false }], current: null, push_key: "BA" } as T;
    if (path === "/devices/code") return { code: "demo-code-0123456789abcd", expires_at: Date.now() / 1000 + 600 } as T;
    if (path === "/computers/pairing") throw new Transient("503 link_unavailable");
    if (method === "DELETE") throw new Rejected(404, { code: "not_found", message: "mock: no such computer" });
    if (method === "PUT" || method === "PATCH") throw new Rejected(404, { code: "not_found", message: "mock: nothing to change here" });
    const answer = tools(method, path, body);
    // Installing adds bots to the directory, as on the server.
    if (method === "POST" && path === "/templates/install") this.join(answer as Bot[]);
    if (method === "POST" && path === "/kits/install") {
      const kit = answer as { names: string[]; team: { lead: string; helpers: string[] } };
      this.join([kit.team.lead, ...kit.team.helpers].map((name, i) => ({ name, persona: `Your name is 「${kit.names[i] ?? name}」. Your job: \n\n`, model: "deepseek-flash", tools: [], memory: name, hosts: [], harness: "dqx", computer: null, label: null, face: null })));
    }
    return answer as T;
  }

  /** Fills what the server fills on read (dqx/app/bots.py DEFAULTS). */
  private join(bots: (Omit<Bot, "harness" | "computer" | "label" | "face"> & Partial<Bot>)[]): void {
    const fresh = bots.filter((b) => !this.server.bots.some((x) => x.name === b.name)).map(({ name, persona, model, tools, memory, hosts, harness, computer, label, face }) => ({ name, persona, model, tools, memory, hosts, harness: harness ?? "dqx", computer: computer ?? null, label: label ?? null, face: face ?? null }));
    if (fresh.length > 0) this.server = reduce(this.server, { type: "bots", bots: [...this.server.bots, ...fresh] });
  }

  async tasks(): Promise<{ pages: Task[]; cursor: number }> {
    await this.network();
    return this.desk.read();
  }

  async createTask(request_id: string, task: NewTask): Promise<{ id: string }> {
    await this.network();
    return this.desk.create(request_id, task);
  }

  async changeTask(id: string, request_id: string, revision: number, action: TaskAction): Promise<void> {
    await this.network();
    this.desk.change(id, request_id, revision, action);
  }

  async taskHistory(id: string): Promise<Edition[]> {
    await this.network();
    return this.desk.history(id);
  }

  async uploadFile(_request_id: string, name: string): Promise<StoredFile> {
    await this.network();
    return this.desk.upload(name);
  }

  async updateFile(): Promise<void> {
    await this.network();
  }

  /** The next answer to a card is refused as already handled, as if another device answered first. */
  answeredElsewhere(): void {
    this.elsewhere++;
  }

  private receipt<T>(value: T): T {
    if (this.lostReceipts > 0) {
      this.lostReceipts--;
      throw new TypeError("mock: the receipt was lost on the way back");
    }
    return value;
  }

  async submit(_session: string, thread: string, request_id: string, input: string): Promise<SubmitReceipt> {
    await this.network();
    let receipt = this.receipts.get(request_id);
    if (!receipt) {
      receipt = this.replay(thread, request_id, input);
      this.receipts.set(request_id, receipt);
    }
    if (this.lostReceipts > 0) {
      this.lostReceipts--;
      throw new TypeError("mock: the receipt was lost on the way back");
    }
    return receipt;
  }

  /** As the server does: the same bot again changes nothing, another bot is refused. */
  async assign(session: string, thread: string, _request_id: string, bot: string): Promise<Thread> {
    await this.network();
    const known = this.server.threads[thread];
    if (known) {
      if (known.bot !== bot) throw new Rejected(409, { code: "bot_conflict", message: "mock: the thread is another bot's" });
      return structuredClone(known);
    }
    if (!this.server.bots.some((b) => b.name === bot)) throw new Rejected(404, { code: "not_found", message: "mock: no such bot" });
    const binding: Thread = { session, id: thread, bot, parent: null, kind: "chat", created_at: this.now() / 1000 };
    this.emitEvent({ id: 0, session, thread, turn: null, type: "thread.bound", at: 0, data: { thread: binding } });
    return structuredClone(binding);
  }

  /** Drops every open stream and refuses requests for this long. The server keeps running. */
  offline(ms: number): void {
    this.offlineUntil = this.now() + ms;
    for (const listener of [...this.listeners, ...this.taskListeners]) listener.drop(new TypeError("mock: connection lost"));
  }

  /** The next submit reaches the server but its answer never arrives, so the page retries. */
  loseNextReceipt(): void {
    this.lostReceipts++;
  }

  /** Another device sends a message: the server runs it even while this page is cut off. */
  fromAnotherDevice(input: string, thread = "main"): void {
    this.replay(thread, `device-${this.replays}`, input);
  }

  /**
   * Something of every kind that runs on its own clock, each with a run behind it: a routine and a
   * reminder of DQX's, a helper's routine, a watched page, a reply being waited for, an item with a
   * wake-up, and pages that look again. For 定时任务 and for the chats that show their results.
   */
  planned(): void {
    const now = this.now() / 1000;
    const at = (days: number, hour: number, minute = 0) => {
      const d = new Date(this.now());
      d.setDate(d.getDate() + days);
      d.setHours(hour, minute, 0, 0);
      return d.getTime() / 1000;
    };
    const helper = (name: string, tools: string[]): Bot => ({ name, persona: "", model: "deepseek-flash", tools, memory: name, hosts: [], harness: "dqx", computer: null, label: null, face: null });
    this.join([helper("brief", ["calendar_list", "mail_search", "schedule"]), helper("remind", ["follow_up", "schedule", "watch_add"]), helper("calendar", ["calendar_list", "calendar_create"]), helper("mail", ["mail_search", "mail_read", "track_reply"])]);
    const lead = this.server.threads.main?.bot ?? "dqx";
    const send = (thread: string, type: string, data: Record<string, unknown>, turn: string | null = null) =>
      this.emitEvent({ id: 0, session: "main", thread, turn, type, at: 0, data });
    const bind = (thread: string, bot: string, kind = "main") =>
      send(thread, "thread.bound", { thread: { session: "main", id: thread, bot, parent: null, kind, created_at: now } });
    let n = 0;
    const ran = (thread: string, origin: string, asked: string, answer: string) => {
      const turn = `planned-${++n}`;
      send(thread, "turn.queued", { request_id: turn }, turn);
      send(thread, "message.committed", { role: "user", content: [{ type: "text", text: asked }], origin }, turn);
      send(thread, "turn.started", { run: 1 }, turn);
      send(thread, "message.committed", { role: "assistant", content: [{ type: "text", text: answer }] }, turn);
      send(thread, "turn.succeeded", {}, turn);
    };
    const timer = (id: string, thread: string, item: string | null, due_at: number, schedule: string | null, input: string) =>
      send(thread, "timer.armed", { id, thread, item, due_at, schedule, input, status: "armed", created_at: now });

    bind("routine-week", lead);
    timer("tm-week", "routine-week", null, at(((8 - new Date(this.now()).getDay()) % 7) || 7, 9), "0 1 * * 1", "每周一列出这周的截止日期");
    ran("routine-week", "timer", "Timer due (late by 1 seconds): 每周一列出这周的截止日期", "这周 3 个截止日期：周二交报销，周三交签证材料，周五交季度总结。");
    timer("tm-cancel", "main", null, at(2, 9), null, "酒店免费取消截止前提醒我");

    bind("routine-brief", "brief");
    timer("tm-brief", "routine-brief", null, at(1, 8), "0 0 * * *", "早报：今天的日程、要回的信、快到的截止日");
    ran("routine-brief", "timer", "Timer due (late by 2 seconds): 早报：今天的日程、要回的信、快到的截止日", "早上好。今天 2 个会：10:00 周会，15:00 和周老师聊合作。要回的信 1 封。");

    bind("watch-site", "remind");
    send("watch-site", "watch.added", { id: "w-site", item: null, thread: "watch-site", source: { kind: "page", url: "https://example.com/notice", prompt: "官网写了开放日期就告诉我" }, interval: 86400, status: "active", due: at(1, 10), created_at: now });
    ran("watch-site", "watch", "The watched page changed.", "官网更新了：12 月 28 日照常开放。");

    bind("item-reply", "mail", "item");
    send("item-reply", "item.updated", { id: "it-reply", session: "main", thread: "item-reply", bot: "mail", title: "等投稿系统的回信", status: "open", state: { kind: "reply", stage: "等回信", mode: "first" }, revision: 1, created_at: now, updated_at: now });
    send("item-reply", "watch.added", { id: "it-reply", item: "it-reply", thread: "item-reply", source: { kind: "mail", prompt: "投稿系统发来的信" }, interval: 1800, status: "active", due: now + 1800, created_at: now, progress: { checked: 12, matches: 0, pending: 0, more: false, through: now - 600, problem: null } });

    bind("item-meet", "calendar", "item");
    send("item-meet", "item.updated", { id: "it-meet", session: "main", thread: "item-meet", bot: "calendar", title: "周五和周老师的会", status: "open", state: { stage: "等周老师确认时间" }, revision: 1, created_at: now, updated_at: now });
    timer("tm-meet", "item-meet", "it-meet", at(1, 15), null, "周四下午再确认一次时间");
    ran("item-meet", "item", "Item woke: a reply arrived.", "周老师回了，周五 15:00 可以，日历里先占上了。");

    const page = (over: Partial<Task> & Record<string, unknown>): Task => ({
      id: "", revision: 1, edition: 1, goal: "", title: "", summary: "", sections: [], sources: [], changes: [], headline: "", status: "ready", error: "",
      watch: false, archived: false, unread: false, updated: now, checked: now, ...over,
    });
    this.desk.seed([
      page({ id: "p-weekly", title: "本周周报草稿", goal: "每周五写周报草稿", headline: "第 3 版：灰度中的没写成上线", team: { lead: "brief", name: "早报 bot", helpers: [], mode: "page", scope: {}, routine: { name: "", timeZone: "Asia/Shanghai", enabled: true, due: at(5 - new Date(this.now()).getDay() > 0 ? 5 - new Date(this.now()).getDay() : 7, 18), days: [5], time: "18:00" } } }),
      page({ id: "p-fare", title: "去大阪的机票", goal: "盯着这条航线的价格", watch: true, headline: "今天比昨天便宜 ¥120" }),
      page({
        id: "p-line",
        title: "截稿日期那一行",
        goal: "截稿日期变了就告诉我",
        watch: true,
        headline: "还是 3 月 15 日",
        team: { lead: "remind", name: "提醒 bot", helpers: [], mode: "page", scope: {} },
        observer: { rule: { needle: "截稿日期", kind: "change", number: 0, threshold: "" }, readings: [{ at: now - 3600, line: "截稿日期：3 月 15 日", value: "3 月 15 日", state: "normal", alert: false, headline: "还是 3 月 15 日", edition: 1 }] },
      }),
    ]);
  }

  /** How many Turns the server accepted: a retried message must not make two. */
  turnCount(): number {
    return this.log.filter((e) => e.type === "turn.queued").length;
  }

  private replay(thread: string, request_id: string, input: string): SubmitReceipt {
    const recording = this.recording(scenarioFor(input));
    const [command, ...answers] = recording.commands;
    if (!command) throw new Error(`${recording.scenario} has no command`);
    const recorded = (command.response as SubmitReceipt).turn;
    const n = ++this.replays;
    // Every id in a recording is opaque hex; suffixing them keeps two replays of one recording apart.
    const rename = <T>(data: T): T => JSON.parse(JSON.stringify(data).replace(/\b[0-9a-f]{32}\b/g, (id) => `${id}-${n}`)) as T;
    const turn = `${recorded.id}-${n}`;
    let userText = true;

    // Frames from one command to the next belong to that command; the owner's answer starts the next stretch.
    const play = (from: number, to: number, start: number, answer?: string) => {
      for (const frame of recording.frames) {
        if (frame.t_ms < from || frame.t_ms >= to) continue;
        const delay = Math.max(0, frame.t_ms - start) / this.speed;
        const data = rename(frame.data);
        setTimeout(() => {
          if (frame.kind === "delta") return this.emitDelta(data as Delta);
          const event = data as Event;
          if (event.type === "turn.queued" && event.turn === turn) {
            // A helper's own chat runs as that helper, as the server binds it.
            const binding = this.server.threads[thread];
            const bot = binding && this.server.bots.find((b) => b.name === binding.bot);
            event.data = { ...event.data, request_id, ...(binding && bot ? { binding, bot } : {}) };
          }
          if (event.type === "interaction.resolved" && answer) event.data = { ...event.data, request_id: answer };
          // The recording asked its own question; show the one the owner typed.
          if (event.type === "message.committed" && event.data.role === "user" && userText) {
            userText = false;
            event.data = { ...event.data, content: [{ type: "text", text: input }] };
          }
          // A helper's thread keeps its own id.
          this.emitEvent({ ...event, thread: event.thread === "main" ? thread : event.thread });
        }, delay);
      }
    };
    const first = answers[0];
    play(0, first ? first.t_ms : Infinity, command.t_ms);
    answers.forEach((next, i) => {
      const card = /\/interactions\/([^/]+)\/respond/.exec(next.path)?.[1];
      if (!card) return;
      const end = answers[i + 1]?.t_ms ?? Infinity;
      this.cards.set(rename(card), {
        command: next,
        turn,
        used: false,
        play: (answer) => play(next.t_ms, end, next.t_ms, answer),
      });
    });
    const at = this.now() / 1000;
    return { turn: { ...recorded, id: turn, thread, request_id, created_at: at, updated_at: at } };
  }

  private emitEvent(recorded: Event): void {
    const at = this.now() / 1000;
    // A recorded card's deadline was a day after it was recorded: keep that distance from now, or it plays already expired.
    const due = recorded.type === "interaction.requested" && typeof recorded.data.deadline === "number" && recorded.at > 0;
    const data = due ? { ...recorded.data, deadline: at + (recorded.data.deadline as number) - recorded.at } : recorded.data;
    const event: Event = { ...recorded, data, id: ++this.lastId, at };
    this.log.push(event);
    this.server = reduce(this.server, { type: "event", event });
    this.broadcast((h) => h.onEvent(event));
  }

  private emitDelta(delta: Delta): void {
    this.broadcast((h) => h.onDelta(delta));
  }

  // A page that cannot fold a frame loses its stream, as it would on a real connection.
  private broadcast(send: (handlers: StreamHandlers) => void): void {
    for (const listener of [...this.listeners]) {
      try {
        send(listener.handlers);
      } catch (error) {
        listener.drop(error);
      }
    }
  }

  private async network(): Promise<void> {
    await new Promise((resolve) => setTimeout(resolve, this.latency));
    if (this.now() < this.offlineUntil) throw new TypeError("mock: offline");
  }

  private recording(name: string): Recording {
    const recording = this.recordings[name];
    if (!recording) throw new Error(`no recording named ${name}`);
    return recording;
  }
}

/** The recordings in src/mock/fixtures, by scenario name. */
export function loadRecordings(): Record<string, Recording> {
  const files = import.meta.glob<Recording>("./fixtures/*.json", { eager: true, import: "default" });
  return Object.fromEntries(Object.values(files).map((r) => [r.scenario, r]));
}
