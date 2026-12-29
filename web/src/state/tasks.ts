import type { Backend } from "../api/client";
import { isTransient, Rejected, Unauthorized } from "../api/errors";
import type { Attachment, Edition, NewTask, StoredFile, Task, TaskAction } from "../api/pages";
import type { Env } from "./store";

const SESSION = "pages";
const RETRY_MS = [700, 2_000, 5_000, 15_000];

export interface Tasks {
  list: Task[];
  loaded: boolean;
}

/** The owner's tasks. The server's list is the truth; its events only say when to read it again. */
export class TaskStore {
  private state: Tasks = { list: [], loaded: false };
  private cursor = 0;
  private nap: AbortController | null = null;
  private last: Promise<unknown> = Promise.resolve();
  private readonly listeners = new Set<() => void>();

  constructor(
    private readonly backend: Backend,
    private readonly env: Env,
    private readonly onUnauthorized: () => void,
  ) {}

  getState = (): Tasks => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  /** Follows the list until stopped. */
  start(): () => void {
    const stop = new AbortController();
    this.follow(stop.signal).catch((error: unknown) => console.error("DQX: stopped following tasks", error));
    return () => stop.abort();
  }

  /** Reconnects now instead of waiting out the backoff. */
  wake(): void {
    this.nap?.abort();
  }

  async create(task: NewTask): Promise<string> {
    const id = this.env.requestId();
    const { id: made } = await this.attempt(() => this.backend.createTask(id, task));
    await this.read();
    return made;
  }

  /** Resolves to what went wrong in words, or null. A stale page is read again, so the owner decides on what is there now. */
  change(task: Task, action: TaskAction): Promise<string | null> {
    // One at a time: a second change waits to learn the version the first one made.
    const done = this.last.then(() => this.apply(task, action));
    this.last = done;
    return done;
  }

  private async apply(task: Task, action: TaskAction, retry = action.action === "refine"): Promise<string | null> {
    const id = this.env.requestId();
    const revision = this.state.list.find((t) => t.id === task.id)?.revision ?? task.revision;
    try {
      await this.attempt(() => this.backend.changeTask(task.id, id, revision, action));
      await this.read();
      return null;
    } catch (error) {
      if (error instanceof Rejected && error.status === 409) {
        await this.read().catch(() => undefined);
        // What the owner asks for next holds on any version. A pick or an edit may be about a row that is gone, so they look first.
        if (retry) return this.apply(task, action, false);
        return "这一页刚更新过，看一眼新的再改。";
      }
      return explain(error);
    }
  }

  history(task: Task): Promise<Edition[]> {
    return this.backend.taskHistory(task.id);
  }

  upload(name: string, content: string): Promise<StoredFile> {
    const id = this.env.requestId();
    return this.attempt(() => this.backend.uploadFile(id, name, content));
  }

  /** Sends a new version of a file handed over earlier. False when the server no longer keeps that file. */
  async update(ref: string, content: string): Promise<boolean> {
    const id = this.env.requestId();
    try {
      await this.attempt(() => this.backend.updateFile(ref, id, content));
      return true;
    } catch (error) {
      if (error instanceof Rejected && error.status === 404) return false;
      throw error;
    }
  }

  /** Retries with the same request id, so the server acts at most once. */
  private async attempt<T>(call: () => Promise<T>): Promise<T> {
    try {
      return await call();
    } catch (error) {
      if (!isTransient(error)) throw error;
      await this.env.sleep(800, new AbortController().signal);
      return call();
    }
  }

  private async read(): Promise<void> {
    const { pages, cursor } = await this.backend.tasks();
    if (cursor < this.cursor) return;
    this.cursor = cursor;
    this.state = { list: pages, loaded: true };
    for (const listener of [...this.listeners]) listener();
  }

  private async follow(signal: AbortSignal): Promise<void> {
    for (let failures = 0; !signal.aborted; failures++) {
      try {
        await this.read();
        let reading: Promise<void> | null = null;
        let again = false;
        const refresh = () => {
          if (reading) {
            again = true;
            return;
          }
          reading = this.read()
            .catch(() => undefined)
            .finally(() => {
              reading = null;
              if (again) {
                again = false;
                refresh();
              }
            });
        };
        await this.backend.events(SESSION, this.cursor, signal, {
          onOpen: () => (failures = 0),
          onEvent: refresh,
          onDelta: () => undefined,
        });
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof Unauthorized) return this.onUnauthorized();
        if (!isTransient(error)) throw error;
      }
      if (signal.aborted) return;
      this.nap = new AbortController();
      await this.env.sleep(RETRY_MS[Math.min(failures, RETRY_MS.length - 1)] ?? 15_000, AbortSignal.any([signal, this.nap.signal]));
      this.nap = null;
    }
  }
}

/** The server words its refusals for the owner. */
export function explain(error: unknown): string {
  if (error instanceof Rejected) return error.error.message;
  if (isTransient(error)) return "没连上服务器，刚才的还在，再试一次。";
  throw error;
}

/** What is said of a task on one line. */
export function taskLine(t: Task): { text: string; tone: "busy" | "bad" | "new" | "" } {
  if (t.status === "error") return { text: t.error || "这次没整理成", tone: "bad" };
  if (t.status === "queued") return { text: "排上了", tone: "busy" };
  if (t.status === "reading") return { text: "在读资料", tone: "busy" };
  if (t.status === "writing") return { text: "在整理", tone: "busy" };
  if (t.unread) return { text: t.headline || "有更新", tone: "new" };
  return { text: t.headline || t.summary, tone: "" };
}

/** Splits what was pasted: links become links, the rest stays in the sentence. */
export function linksIn(text: string): Extract<Attachment, { type: "url" }>[] {
  return [...new Set(text.match(/https:\/\/[^\s，。；、）)」]+/g) ?? [])].map((url) => ({ type: "url", url }));
}
