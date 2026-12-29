import type {
  Answer,
  Bot,
  Compaction,
  Delta,
  Event,
  Group,
  GroupMessage,
  Interaction,
  Item,
  Message,
  Notification, Plan,
  Snapshot,
  Thread,
  Timer,
  ToolRun,
  ToolState,
  Turn,
  TurnStatus,
  Wait,
  Watch,
} from "../api/types";

/**
 * What the model is typing for one Turn. Never stored by the server, never
 * replayed. A preview with a gap missed frames (the reader fell behind or was
 * reconnecting): showing the rest would show the middle of a sentence, so it
 * stays empty until the message is committed or the next model call starts.
 */
export interface Preview {
  run: number;
  seq: number;
  text: string;
  gap: boolean;
}

/** A steer the server accepted but the running Turn has not read yet. */
export interface Steer {
  request_id: string;
  turn: string;
  thread: string;
  text: string;
}

/** A message the owner sent that the server has not yet confirmed. */
export interface Outgoing {
  request_id: string;
  thread: string;
  text: string;
  at: number;
  failed: boolean;
}

/**
 * A command the owner issued that the server has not yet shown the effect of.
 * `key` names the target (one card, one Turn, one item), so a second click on
 * the same target finds the first. The request id is kept with the content it
 * was made for: a retry reuses both, a different decision gets a new id.
 */
export interface Command {
  key: string;
  request_id: string;
  /** What was asked, to tell a retry from a different request on the same target. */
  payload: string;
  /**
   * sending: on its way, retried by the store. accepted: the server took it; the effect is shown by an event.
   * failed: never reached the server, safe to retry. conflict: the server says it is no longer applicable.
   */
  phase: "sending" | "accepted" | "failed" | "conflict";
  message?: string;
}

/** Where group messages wait to be sent. Not a thread on the server: names there are ids, never this. */
export const GROUP = "@group";

/**
 * How a card was closed, kept to word the tool row after the card is gone, by `turn:call`: a finished
 * Turn's runs are dropped, and then the row has only the call to go by. The snapshot brings back the
 * refusals; the rest last while this page is open.
 */
export type Closed = Answer["decision"] | "expired" | "cancelled";

/**
 * The session as the client knows it. The fields up to `threads` mirror the
 * server's snapshot; the rest exist only while this page is open.
 */
export interface State {
  cursor: number;
  /** The first snapshot has arrived. A new server's cursor is 0, so the cursor cannot tell. */
  loaded: boolean;
  messages: Message[];
  /** When each message was committed, in seconds, by message id. */
  said: Record<number, number>;
  turns: Record<string, Turn>;
  interactions: Record<string, Interaction>;
  toolRuns: Record<string, ToolRun>;
  items: Record<string, Item>;
  /** By item id. */
  plans: Record<string, Plan>;
  notifications: Record<string, Notification>;
  /** Notification ids in arrival order (snapshot order, then deliveries); object key order sorts numeric-looking ids. */
  noteOrder: string[];
  timers: Record<string, Timer>;
  watches: Record<string, Watch>;
  bots: Bot[];
  threads: Record<string, Thread>;
  group: Group | null;
  timeline: GroupMessage[];
  compactions: Compaction[];
  /** Why a notification was or was not sent now, from notify.decided. */
  decisions: Record<string, { decision: string; reason: string }>;
  /** By execution id: what became of its card. */
  closed: Record<string, Closed>;
  commands: Record<string, Command>;
  previews: Record<string, Preview>;
  /** Not in the snapshot: after a reload, a steer shows up once it is committed. */
  steers: Record<string, Steer>;
  outgoing: Outgoing[];
}

export type Action =
  | { type: "bound"; thread: Thread }
  | { type: "snapshot"; snapshot: Snapshot }
  | { type: "event"; event: Event }
  | { type: "delta"; delta: Delta }
  /** The event stream opened again. Deltas are not replayed, so no preview can carry on from where it stopped. */
  | { type: "reconnected" }
  /** The store issued, retried or got an answer for a command. */
  | { type: "command"; command: Command }
  | { type: "command_clear"; key: string }
  /** An item the server returned from a write or a read; a newer revision wins. */
  | { type: "item"; item: Item }
  /** The bot directory as just read: its changes are not in this session's events. */
  | { type: "bots"; bots: Bot[] }
  /** The server's 200 receipt for stopping an independent timer or watch: it no longer wakes anything. */
  | { type: "wake_stopped"; id: string; kind: "timer" | "watch" }
  | { type: "send"; request_id: string; thread: string; text: string; at: number }
  | { type: "send_failed"; request_id: string }
  /** A group message was taken: it shows from the timeline, which does not carry the request id. */
  | { type: "sent"; request_id: string }
  | { type: "resend"; request_id: string };

export const empty: State = {
  cursor: 0,
  loaded: false,
  messages: [],
  said: {},
  turns: {},
  interactions: {},
  toolRuns: {},
  items: {},
  plans: {},
  notifications: {},
  noteOrder: [],
  timers: {},
  watches: {},
  bots: [],
  threads: {},
  group: null,
  timeline: [],
  compactions: [],
  decisions: {},
  closed: {},
  commands: {},
  previews: {},
  steers: {},
  outgoing: [],
};

export function reduce(state: State, action: Action): State {
  switch (action.type) {
    case "snapshot":
      return fromSnapshot(state, action.snapshot);
    case "event":
      return applyEvent(state, action.event);
    case "delta":
      return applyDelta(state, action.delta);
    case "reconnected":
      return Object.keys(state.previews).length === 0 ? state : { ...state, previews: {} };
    case "send":
      return {
        ...state,
        outgoing: [
          ...state.outgoing,
          { request_id: action.request_id, thread: action.thread, text: action.text, at: action.at, failed: false },
        ],
      };
    case "command":
      return { ...state, commands: { ...state.commands, [action.command.key]: action.command } };
    case "command_clear":
      return { ...state, commands: without(state.commands, action.key) };
    case "item":
      return upsertItem(state, action.item);
    case "bots":
      return { ...state, bots: action.bots };
    /** The server's answer to binding a thread; its thread.bound event says the same later. */
    case "bound":
      return { ...state, threads: { ...state.threads, [action.thread.id]: action.thread } };
    case "wake_stopped":
      return dropWake(state, action.id, action.kind);
    case "sent":
      return { ...state, outgoing: state.outgoing.filter((o) => o.request_id !== action.request_id) };
    case "send_failed":
      return markOutgoing(state, action.request_id, true);
    case "resend":
      return markOutgoing(state, action.request_id, false);
  }
}

function fromSnapshot(state: State, snapshot: Snapshot): State {
  // A stop whose timer or watch is gone from a fresh snapshot has nothing left to show.
  const live = new Set([...snapshot.timers, ...snapshot.watches].map((w) => `wake:${w.id}`));
  const commands = Object.fromEntries(Object.entries(state.commands).filter(([k]) => !k.startsWith("wake:") || live.has(k)));
  return {
    ...state,
    commands,
    cursor: snapshot.cursor,
    loaded: true,
    messages: snapshot.messages.map(({ at: _at, ...m }) => m),
    said: Object.fromEntries(snapshot.messages.map((m) => [m.id, m.at])),
    turns: byKey(snapshot.turns, (t) => t.id),
    interactions: byKey(snapshot.interactions, (i) => i.id),
    toolRuns: byKey(snapshot.tool_runs, (r) => r.execution_id),
    closed: { ...state.closed, ...Object.fromEntries(snapshot.refused.map((r) => [`${r.turn}:${r.call_id}`, r.how])) },
    items: byKey(snapshot.items, (i) => i.id),
    plans: byKey(snapshot.plans ?? [], (p) => p.item),
    notifications: byKey(snapshot.notifications, (n) => n.id),
    noteOrder: [...new Set(snapshot.notifications.map((n) => n.id))],
    timers: byKey(snapshot.timers, (t) => t.id),
    watches: byKey(snapshot.watches, (w) => w.id),
    bots: snapshot.bots,
    threads: byKey(snapshot.threads, (t) => t.id),
    group: snapshot.group,
    timeline: snapshot.timeline,
    compactions: snapshot.compactions,
    previews: {},
  };
}

function upsertItem(state: State, item: Item): State {
  const known = state.items[item.id];
  if (known && known.revision > item.revision) return state;
  // A newer revision settles any command made against an older one. A refusal's message stays until the
  // owner acts again, so the refreshed item does not wipe the reason it was refreshed; a same-revision
  // replay settles nothing.
  const key = `item:${item.id}`;
  const pending = state.commands[key];
  const settle = pending && pending.phase !== "conflict" && (!known || item.revision > known.revision);
  const commands = settle ? without(state.commands, key) : state.commands;
  return { ...state, items: { ...state.items, [item.id]: item }, commands };
}

/**
 * A timer or watch that no longer wakes anything, from the stop receipt or its event, whichever comes first.
 * Either settles the stop command; a refusal's message (phase conflict) stays so the owner sees why.
 */
function dropWake(state: State, id: string, kind: "timer" | "watch"): State {
  const key = `wake:${id}`;
  const pending = state.commands[key];
  const commands = pending && pending.phase !== "conflict" ? without(state.commands, key) : state.commands;
  return kind === "timer"
    ? { ...state, timers: without(state.timers, id), commands }
    : { ...state, watches: without(state.watches, id), commands };
}

function applyEvent(state: State, event: Event): State {
  // Replays after a reconnect can overlap what we already folded.
  if (event.id <= state.cursor) return state;
  const handler = HANDLERS[event.type];
  const next = handler ? handler(state, event) : state;
  return { ...next, cursor: event.id };
}

type Handler = (state: State, event: Event) => State;

// Each committed event type changes the state in exactly one way. Types not
// listed here belong to later phases or to other clients and are ignored.
const HANDLERS: Record<string, Handler> = {
  "turn.queued": (state, e) => {
    const id = turnOf(e);
    const request_id = e.data.request_id as string;
    const turn: Turn = {
      id,
      session: e.session,
      thread: e.thread,
      request_id,
      status: "QUEUED",
      wait: null,
      runs: 0,
      error: null,
      created_at: e.at,
      updated_at: e.at,
    };
    const binding = e.data.binding as Thread | undefined;
    return {
      ...state,
      threads: binding ? { ...state.threads, [binding.id]: binding } : state.threads,
      turns: { ...state.turns, [id]: turn },
      outgoing: state.outgoing.filter((o) => o.request_id !== request_id),
    };
  },
  "turn.started": (state, e) => {
    const id = turnOf(e);
    const next = updateTurn(state, e, { status: "RUNNING", runs: e.data.run as number, wait: null });
    return { ...next, previews: without(next.previews, id) };
  },
  "turn.waiting": (state, e) => updateTurn(state, e, { status: "WAITING", wait: e.data as unknown as Wait }),
  "turn.succeeded": (state, e) => closeTurn(state, e),
  "turn.cancelled": (state, e) => closeTurn(state, e),
  "turn.failed": (state, e) => {
    const id = turnOf(e);
    const next = updateTurn(state, e, { status: "FAILED", wait: null, error: e.data.error as Turn["error"] });
    return {
      ...next,
      commands: without(next.commands, `cancel:${id}`),
      toolRuns: dropRunsOf(next.toolRuns, id),
      previews: without(next.previews, id),
      steers: dropSteersOf(next.steers, id),
    };
  },
  "message.committed": (state, e) => {
    const id = turnOf(e);
    const message: Message = {
      id: e.id,
      thread: e.thread,
      turn: id,
      role: e.data.role as Message["role"],
      content: e.data.content as Message["content"],
      origin: (e.data.origin as Message["origin"] | undefined) ?? null,
    };
    const previews = message.role === "assistant" ? without(state.previews, id) : state.previews;
    return {
      ...state,
      messages: [...state.messages, message],
      said: { ...state.said, [message.id]: e.at },
      toolRuns: markApplied(state.toolRuns, message),
      previews,
    };
  },
  "tool.requested": (state, e) => {
    const d = e.data;
    const run: ToolRun = {
      execution_id: d.execution_id as string,
      turn: d.turn as string,
      call_id: d.call_id as string,
      name: d.name as string,
      arguments: d.arguments as Record<string, unknown>,
      replay: d.replay as ToolRun["replay"],
      state: d.state as ToolState,
      result: null,
      applied: null,
    };
    return { ...state, toolRuns: { ...state.toolRuns, [run.execution_id]: run } };
  },
  "tool.started": (state, e) => updateRun(state, e),
  "tool.result": (state, e) => updateRun(state, e),
  "tool.unknown": (state, e) => updateRun(state, e),
  "interaction.requested": (state, e) => {
    const d = e.data;
    const interaction: Interaction = {
      id: d.id as string,
      turn: turnOf(e),
      execution_id: d.execution_id as string,
      kind: d.kind as Interaction["kind"],
      prompt: d.prompt as Interaction["prompt"],
      deadline: d.deadline as number | null,
    };
    return {
      ...updateRun(state, e),
      interactions: { ...state.interactions, [interaction.id]: interaction },
    };
  },
  "interaction.resolved": (state, e) => {
    const id = e.data.id as string;
    const card = state.interactions[id];
    const answer = (e.data.answer as { decision?: string } | undefined)?.decision;
    const run = card ? state.toolRuns[card.execution_id] : undefined;
    const how: Closed | undefined = e.data.expired
      ? "expired"
      : e.data.cancelled
        ? "cancelled"
        : (answer as Closed | undefined);
    return {
      ...state,
      interactions: without(state.interactions, id),
      commands: without(state.commands, `respond:${id}`),
      closed: run && how ? { ...state.closed, [`${run.turn}:${run.call_id}`]: how } : state.closed,
    };
  },
  // Items and what wakes them. Ids missing from an event leave the state as it was.
  "item.updated": (state, e) => (typeof e.data.id === "string" ? upsertItem(state, e.data as unknown as Item) : state),
  "plan.updated": (state, e) =>
    typeof e.data.item === "string" ? { ...state, plans: { ...state.plans, [e.data.item]: e.data as unknown as Plan } } : state,
  "timer.armed": (state, e) =>
    typeof e.data.id === "string" ? { ...state, timers: { ...state.timers, [e.data.id]: e.data as unknown as Timer } } : state,
  "timer.fired": (state, e) => {
    const id = e.data.id as string;
    const timer = state.timers[id];
    if (!timer) return state;
    const next = e.data.next_due as number | null | undefined;
    if (next == null) return dropWake(state, id, "timer");
    return { ...state, timers: { ...state.timers, [id]: { ...timer, due_at: next } } };
  },
  "watch.added": (state, e) =>
    typeof e.data.id === "string" ? { ...state, watches: { ...state.watches, [e.data.id]: e.data as unknown as Watch } } : state,
  "watch.progress": (state, e) => {
    const id = e.data.id;
    const known = typeof id === "string" ? state.watches[id] : undefined;
    if (!known || typeof id !== "string") return state;
    const due = e.data.due;
    return {
      ...state,
      watches: {
        ...state.watches,
        // Fields the event carries overwrite; absent ones keep what was known (contract 9: 按 id 覆盖同名字段).
        [id]: {
          ...known,
          ...("progress" in e.data ? { progress: (e.data.progress as Watch["progress"]) ?? null } : {}),
          ...(typeof due === "number" || due === null ? { due } : {}),
        },
      },
    };
  },
  "watch.ended": (state, e) => (typeof e.data.id === "string" ? dropWake(state, e.data.id, "watch") : state),
  "timer.cancelled": (state, e) => (typeof e.data.id === "string" ? dropWake(state, e.data.id, "timer") : state),
  "notify.decided": (state, e) =>
    typeof e.data.id === "string"
      ? {
          ...state,
          decisions: {
            ...state.decisions,
            [e.data.id]: { decision: String(e.data.decision), reason: String(e.data.reason ?? "") },
          },
        }
      : state,
  "notify.delivered": (state, e) => {
    const d = e.data;
    if (typeof d.id !== "string") return state;
    const known = state.notifications[d.id];
    const n: Notification = {
      id: d.id,
      item: (d.item as string | null | undefined) ?? null,
      title: String(d.title ?? ""),
      summary: String(d.summary ?? ""),
      source: d.source ?? null,
      reaction: known?.reaction ?? null,
    };
    const noteOrder = state.noteOrder.includes(d.id) ? state.noteOrder : [...state.noteOrder, d.id];
    return { ...state, notifications: { ...state.notifications, [d.id]: n }, noteOrder };
  },
  "notify.feedback": (state, e) => {
    const id = e.data.id as string;
    const known = state.notifications[id];
    const next = { ...state, commands: without(state.commands, `feedback:${id}`) };
    if (!known) return next;
    return { ...next, notifications: { ...state.notifications, [id]: { ...known, reaction: e.data.reaction as Notification["reaction"] } } };
  },
  "group.updated": (state, e) => ({ ...state, group: e.data.group as Group }),
  "thread.bound": (state, e) => {
    const thread = e.data.thread as Thread;
    return { ...state, threads: { ...state.threads, [thread.id]: thread } };
  },
  "group.message": (state, e) => {
    const message = e.data as unknown as GroupMessage;
    // The owner's own line can arrive before its receipt; the first waiting copy of it is this one.
    const mine = message.speaker === "owner" ? state.outgoing.find((o) => o.thread === GROUP && o.text === message.text) : undefined;
    return {
      ...state,
      timeline: [...state.timeline, message],
      outgoing: mine ? state.outgoing.filter((o) => o !== mine) : state.outgoing,
    };
  },
  "context.compacted": (state, e) => ({
    ...state,
    compactions: [
      ...state.compactions,
      { id: e.id, thread: e.thread, turn: turnOf(e), at: e.at, summary: String(e.data.summary ?? ""), tainted: e.data.tainted === true },
    ],
  }),
  "signal.received": (state, e) => {
    const request_id = e.data.request_id as string;
    const outgoing = state.outgoing.filter((o) => o.request_id !== request_id);
    if (e.data.kind !== "steer") return { ...state, outgoing };
    const text = (e.data.payload as { text: string }).text;
    const steer: Steer = { request_id, turn: turnOf(e), thread: e.thread, text };
    return { ...state, outgoing, steers: { ...state.steers, [request_id]: steer } };
  },
  // The steer's text is committed as a message in the same transaction.
  "signal.consumed": (state, e) => ({ ...state, steers: without(state.steers, e.data.request_id as string) }),
};

function turnOf(event: Event): string {
  if (event.turn === null) throw new Error(`${event.type} ${event.id} has no turn`);
  return event.turn;
}

function updateTurn(
  state: State,
  event: Event,
  change: { status: TurnStatus; runs?: number; wait: Wait | null; error?: Turn["error"] },
): State {
  const id = turnOf(event);
  const turn = state.turns[id];
  if (!turn) return state;
  return { ...state, turns: { ...state.turns, [id]: { ...turn, ...change, updated_at: event.at } } };
}

// The snapshot lists only Turns that can still change (or failed), and tool
// runs only for Turns that are running or waiting. Mirror that.
function closeTurn(state: State, event: Event): State {
  const id = turnOf(event);
  return {
    ...state,
    turns: without(state.turns, id),
    commands: without(state.commands, `cancel:${id}`),
    toolRuns: dropRunsOf(state.toolRuns, id),
    previews: without(state.previews, id),
    steers: dropSteersOf(state.steers, id),
  };
}

/** A Turn that ended will never read its pending steers. */
function dropSteersOf(steers: Record<string, Steer>, turn: string): Record<string, Steer> {
  const kept = Object.entries(steers).filter(([, s]) => s.turn !== turn);
  return kept.length === Object.keys(steers).length ? steers : Object.fromEntries(kept);
}

function updateRun(state: State, event: Event): State {
  const key = event.data.execution_id as string;
  const run = state.toolRuns[key];
  if (!run) return state;
  const result = "result" in event.data ? (event.data.result as ToolRun["result"]) : run.result;
  return {
    ...state,
    toolRuns: { ...state.toolRuns, [key]: { ...run, state: event.data.state as ToolState, result } },
  };
}

function markApplied(runs: Record<string, ToolRun>, message: Message): Record<string, ToolRun> {
  const applied = new Set(message.content.flatMap((b) => (b.type === "tool_result" ? [b.tool_use_id] : [])));
  if (applied.size === 0) return runs;
  const next = { ...runs };
  for (const run of Object.values(runs)) {
    if (run.turn === message.turn && applied.has(run.call_id)) next[run.execution_id] = { ...run, applied: message.id };
  }
  return next;
}

function dropRunsOf(runs: Record<string, ToolRun>, turn: string): Record<string, ToolRun> {
  return Object.fromEntries(Object.entries(runs).filter(([, r]) => r.turn !== turn));
}

function applyDelta(state: State, delta: Delta): State {
  const current = state.previews[delta.turn];
  let next: Preview;
  if (delta.seq === 0) {
    next = { run: delta.run, seq: 0, text: delta.text, gap: false };
  } else if (current && !current.gap && current.run === delta.run && current.seq + 1 === delta.seq) {
    next = { ...current, seq: delta.seq, text: current.text + delta.text };
  } else if (current?.gap && current.run === delta.run) {
    return state;
  } else {
    next = { run: delta.run, seq: delta.seq, text: "", gap: true };
  }
  return { ...state, previews: { ...state.previews, [delta.turn]: next } };
}

function markOutgoing(state: State, request_id: string, failed: boolean): State {
  return {
    ...state,
    outgoing: state.outgoing.map((o) => (o.request_id === request_id ? { ...o, failed } : o)),
  };
}

function byKey<T>(items: T[], key: (item: T) => string): Record<string, T> {
  return Object.fromEntries(items.map((item) => [key(item), item]));
}

function without<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) return record;
  const { [key]: _, ...rest } = record;
  return rest;
}
