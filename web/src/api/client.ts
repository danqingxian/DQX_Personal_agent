import { failure } from "./errors";
import type { Edition, NewTask, StoredFile, Task, TaskAction } from "./pages";
import { readEvents, type StreamHandlers } from "./stream";
import type { Answer, Bot, BrowserInput, BrowserView, CommandReceipt, Erased, Erasure, Group, Item, ItemAction, Memory, Snapshot, SubmitReceipt, Thread, Usage, WakeKind, WakeStopReceipt } from "./types";

/**
 * Everything the page asks of a backend. The HTTP client below talks to DQX;
 * the mock in src/mock replays recordings of it. The store sees only this.
 */
export interface Backend {
  snapshot(session: string): Promise<Snapshot>;
  /** Reads events after the cursor until the stream ends, fails or is aborted. */
  events(session: string, after: number, signal: AbortSignal, handlers: StreamHandlers): Promise<void>;
  submit(session: string, thread: string, request_id: string, input: string): Promise<SubmitReceipt>;
  /** Binds a thread to a bot before anything is said in it. 409 when it is already another bot's. */
  assign(session: string, thread: string, request_id: string, bot: string): Promise<Thread>;
  respond(interaction: string, request_id: string, answer: Answer): Promise<CommandReceipt>;
  cancel(turn: string, request_id: string): Promise<CommandReceipt>;
  getItem(id: string): Promise<Item>;
  /** Pause, resume or close an item. The server refuses with item_conflict when the revision is stale. */
  itemAction(
    id: string,
    action: ItemAction,
    request_id: string,
    expected_revision: number,
    outcome?: "done" | "dropped",
  ): Promise<Item>;
  /** Move a reply item's deadline. Refused with item_conflict when the revision is stale. */
  reschedule(id: string, request_id: string, expected_revision: number, deadline: string): Promise<Item>;
  feedback(notification: string, request_id: string, reaction: string): Promise<void>;
  /** Stops an independent timer or watch (item === null). 404, or 409 wake_conflict, when it is not or no longer one. */
  stopWake(session: string, id: string, kind: WakeKind, request_id: string): Promise<WakeStopReceipt>;
  bots(): Promise<{ bots: Bot[]; main: string; models?: string[] }>;
  createBot(request_id: string, bot: Bot): Promise<void>;
  updateBot(name: string, request_id: string, change: Partial<Bot>): Promise<void>;
  /** Refused with 409 for the main bot, and for one that has ever had a thread: its records stay. */
  deleteBot(name: string, request_id: string): Promise<void>;
  setGroup(session: string, create: boolean, request_id: string, members: string[], lead: string): Promise<Group>;
  postGroup(session: string, request_id: string, input: string): Promise<void>;
  /** The bot's browser while the owner holds it. 409 once it has been given back. */
  browserView(handoff: string): Promise<BrowserView>;
  /** Accepted is not done: the picture shows what really happened. */
  browserInput(handoff: string, request_id: string, input: BrowserInput): Promise<void>;
  /** One bot's memory, by its `memory` name; the main bot's when left out. */
  memories(bot?: string): Promise<Memory[]>;
  editMemory(id: string, request_id: string, text: string): Promise<void>;
  deleteMemory(id: string, request_id: string): Promise<void>;
  /** What erasing it for good would remove. Changes nothing. */
  erasure(id: string): Promise<Erasure>;
  /** Erases it with the conversation it came from. `also` adds turns from `mentions`. */
  eraseMemory(id: string, request_id: string, also: string[]): Promise<Erased>;
  usage(): Promise<Usage>;
  tasks(): Promise<{ pages: Task[]; cursor: number }>;
  createTask(request_id: string, task: NewTask): Promise<{ id: string }>;
  /** Refused with 409 when the revision is stale. */
  changeTask(id: string, request_id: string, revision: number, action: TaskAction): Promise<void>;
  taskHistory(id: string): Promise<Edition[]>;
  /** `content` is base64. */
  uploadFile(request_id: string, name: string, content: string): Promise<StoredFile>;
  updateFile(ref: string, request_id: string, content: string): Promise<void>;
  /** The page tools that have no method of their own: jobs, spaces, samples, methods, kits, templates. `path` starts after `/api`. */
  call<T>(method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown): Promise<T>;
}

/** A write that has not answered by now is retried with the same request id. */
const REQUEST_TIMEOUT_MS = 15_000;

export class HttpBackend implements Backend {
  constructor(
    private readonly token: string,
    private readonly base = "/api",
  ) {}

  snapshot(session: string): Promise<Snapshot> {
    return this.request("GET", `/sessions/${enc(session)}/snapshot?media=deferred`);
  }

  events(session: string, after: number, signal: AbortSignal, handlers: StreamHandlers): Promise<void> {
    const url = `${this.base}/sessions/${enc(session)}/events?after=${after}`;
    return readEvents(url, this.headers(), signal, handlers);
  }

  submit(session: string, thread: string, request_id: string, input: string): Promise<SubmitReceipt> {
    return this.request("POST", `/sessions/${enc(session)}/threads/${enc(thread)}/turns`, { request_id, input });
  }

  async assign(session: string, thread: string, request_id: string, bot: string): Promise<Thread> {
    return (await this.request<{ thread: Thread }>("PUT", `/sessions/${enc(session)}/threads/${enc(thread)}`, { request_id, bot })).thread;
  }

  respond(interaction: string, request_id: string, answer: Answer): Promise<CommandReceipt> {
    return this.request("POST", `/interactions/${enc(interaction)}/respond`, { request_id, answer });
  }

  cancel(turn: string, request_id: string): Promise<CommandReceipt> {
    return this.request("POST", `/turns/${enc(turn)}/cancel`, { request_id });
  }

  async getItem(id: string): Promise<Item> {
    return (await this.request<{ item: Item }>("GET", `/items/${enc(id)}`)).item;
  }

  async itemAction(
    id: string,
    action: ItemAction,
    request_id: string,
    expected_revision: number,
    outcome?: "done" | "dropped",
  ): Promise<Item> {
    const body = { request_id, expected_revision, ...(action === "close" ? { outcome } : {}) };
    return (await this.request<{ item: Item }>("POST", `/items/${enc(id)}/${action}`, body)).item;
  }

  async reschedule(id: string, request_id: string, expected_revision: number, deadline: string): Promise<Item> {
    return (await this.request<{ item: Item }>("POST", `/items/${enc(id)}/reschedule`, { request_id, expected_revision, deadline })).item;
  }

  async feedback(notification: string, request_id: string, reaction: string): Promise<void> {
    await this.request("POST", `/notifications/${enc(notification)}/feedback`, { request_id, reaction });
  }

  stopWake(session: string, id: string, kind: WakeKind, request_id: string): Promise<WakeStopReceipt> {
    return this.request("POST", `/sessions/${enc(session)}/wakes/${enc(id)}/stop`, { request_id, kind });
  }

  bots(): Promise<{ bots: Bot[]; main: string; models?: string[] }> {
    return this.request("GET", "/bots");
  }

  async createBot(request_id: string, bot: Bot): Promise<void> {
    await this.request("POST", "/bots", { request_id, bot });
  }

  async updateBot(name: string, request_id: string, change: Partial<Bot>): Promise<void> {
    await this.request("PATCH", `/bots/${enc(name)}`, { request_id, bot: change });
  }

  async deleteBot(name: string, request_id: string): Promise<void> {
    await this.request("DELETE", `/bots/${enc(name)}`, { request_id });
  }

  async setGroup(session: string, create: boolean, request_id: string, members: string[], lead: string): Promise<Group> {
    const body = { request_id, members, default: lead };
    return (await this.request<{ group: Group }>(create ? "POST" : "PUT", `/sessions/${enc(session)}/group`, body)).group;
  }

  async postGroup(session: string, request_id: string, input: string): Promise<void> {
    await this.request("POST", `/sessions/${enc(session)}/group/messages`, { request_id, input });
  }

  browserView(handoff: string): Promise<BrowserView> {
    return this.request("GET", `/browser/${enc(handoff)}`);
  }

  async browserInput(handoff: string, request_id: string, input: BrowserInput): Promise<void> {
    await this.request("POST", `/browser/${enc(handoff)}`, { request_id, ...input });
  }

  async memories(bot?: string): Promise<Memory[]> {
    return (await this.request<{ memories: Memory[] }>("GET", bot ? `/memories?bot=${enc(bot)}` : "/memories")).memories;
  }

  async editMemory(id: string, request_id: string, text: string): Promise<void> {
    await this.request("PATCH", `/memories/${enc(id)}`, { request_id, text });
  }

  async deleteMemory(id: string, request_id: string): Promise<void> {
    await this.request("DELETE", `/memories/${enc(id)}`, { request_id });
  }

  erasure(id: string): Promise<Erasure> {
    return this.request("GET", `/memories/${enc(id)}/erase`);
  }

  eraseMemory(id: string, request_id: string, also: string[]): Promise<Erased> {
    return this.request("POST", `/memories/${enc(id)}/erase`, { request_id, also });
  }

  usage(): Promise<Usage> {
    return this.request("GET", "/usage");
  }

  tasks(): Promise<{ pages: Task[]; cursor: number }> {
    return this.request("GET", "/pages");
  }

  createTask(request_id: string, task: NewTask): Promise<{ id: string }> {
    return this.request("POST", "/pages", { request_id, ...task });
  }

  async changeTask(id: string, request_id: string, revision: number, action: TaskAction): Promise<void> {
    await this.request("POST", `/pages/${enc(id)}`, { request_id, revision, ...action });
  }

  async taskHistory(id: string): Promise<Edition[]> {
    return (await this.request<{ editions: Edition[] }>("GET", `/pages/${enc(id)}/history`)).editions;
  }

  uploadFile(request_id: string, name: string, content: string): Promise<StoredFile> {
    return this.request("POST", "/files", { request_id, name, content });
  }

  async updateFile(ref: string, request_id: string, content: string): Promise<void> {
    await this.request("PUT", `/files/${enc(ref)}`, { request_id, content });
  }

  private headers(): Record<string, string> {
    return { Authorization: `Bearer ${this.token}` };
  }

  call<T>(method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown): Promise<T> {
    return this.request(method, path, body);
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    const response = await fetch(this.base + path, {
      method,
      headers: { ...this.headers(), ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    if (!response.ok) throw await failure(response);
    return (await response.json()) as T;
  }
}

function enc(part: string): string {
  return encodeURIComponent(part);
}
