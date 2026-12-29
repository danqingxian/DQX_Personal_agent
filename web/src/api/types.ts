// Types from docs/CONTRACT.md. This is the only place they are defined; when the
// contract changes, change it here first and let the compiler find the rest.

export type TurnStatus = "QUEUED" | "RUNNING" | "WAITING" | "SUCCEEDED" | "FAILED" | "CANCELLED";

export interface Wait {
  on?: string;
  kind: string;
  /** null while the Turn waits for a signal, such as a computer coming online. */
  interaction: string | null;
  deadline: number | null;
}

export interface Turn {
  id: string;
  session: string;
  thread: string;
  request_id: string;
  status: TurnStatus;
  wait: Wait | null;
  runs: number;
  /** Set only when the Turn failed. */
  error: ApiError | null;
  created_at: number;
  updated_at: number;
}

export type Block =
  | { type: "text"; text: string }
  | { type: "tool_use"; id: string; name: string; input: Record<string, unknown> }
  | { type: "tool_result"; tool_use_id: string; content: string; is_error: boolean };

export type Role = "user" | "assistant";

/** Who wrote a user message: the owner, or the source that woke the bot for them. */
export type Origin = "owner" | "timer" | "watch" | "group" | "item" | "delegate";

export interface Message {
  id: number;
  thread: string;
  turn: string;
  role: Role;
  content: Block[];
  /** Null for assistant messages and tool results. */
  origin: Origin | null;
}

export interface Interaction {
  id: string;
  turn: string;
  execution_id: string;
  /** approval and reconcile are answered by the owner; handoff is answered from the browser page; delegation only shows progress. Others are unknown to this page. */
  kind: "approval" | "reconcile" | "delegation" | "handoff" | (string & {});
  prompt: {
    /** What an opaque argument, such as a page reference, points at. */
    target?: string;
    name: string;
    /** Absent on a handoff and a delegation: only a tool call has them. */
    arguments?: Record<string, unknown>;
    policy?: "always" | "tainted";
    /** Bot names from the parent to the child that is asking. */
    chain?: string[];
    reason?: string;
    url?: string;
  };
  deadline: number | null;
}

export type ToolState =
  | "PENDING"
  | "AWAITING_APPROVAL"
  | "RUNNING"
  | "SUCCEEDED"
  | "FAILED"
  | "DENIED"
  | "UNKNOWN"
  | "WAITING";

export interface ToolResult {
  content: string;
  is_error: boolean;
}

export interface ToolRun {
  execution_id: string;
  turn: string;
  call_id: string;
  name: string;
  arguments: Record<string, unknown>;
  replay: "safe" | "query" | "never";
  state: ToolState;
  result: ToolResult | null;
  applied: number | null;
}

export type ItemStatus = "open" | "paused" | "done" | "dropped";

export interface Item {
  id: string;
  session: string;
  thread: string;
  bot: string;
  title: string;
  status: ItemStatus;
  state: Record<string, unknown>;
  revision: number;
  created_at: number;
  updated_at: number;
}

/** One dated step of a long goal. `proof` is what the separate check quoted when it said yes. */
export interface Step {
  id: number;
  title: string;
  done_when: string;
  due: number;
  status: "open" | "done";
  proof: { from: string; at: string; quote: string } | null;
}

/** An item's steps. The counts are the server's own, never the model's. */
export interface Plan {
  item: string;
  goal: string;
  steps: Step[];
  /** Days between reviews, and when the next one is. */
  every: number;
  due: number;
  /** Reviews in a row with something late and nothing finished. */
  missed: number;
  /** Times rewritten since a step was last finished. */
  rewrites: number;
}

export type Reaction = "useful" | "not_useful" | "never";

/** A proactive message delivered to the main chat. */
export interface Notification {
  id: string;
  item: string | null;
  title: string;
  summary: string;
  source: unknown;
  /** Null until the owner reacts. */
  reaction: Reaction | "ignored" | null;
}

export interface Timer {
  id: string;
  thread: string;
  item: string | null;
  due_at: number;
  schedule: unknown;
  input: unknown;
  status: string;
  created_at?: number;
}

/** What an independent arrangement is, for the stop request (contract 9). */
export type WakeKind = "timer" | "watch";

/** Receipt of stopping an independent timer or watch: it has stopped. */
export interface WakeStopReceipt {
  id: string;
  kind: WakeKind;
}

/** Mail-watch progress. `through` is when the last full check sampled the inbox (Unix s), never the current time. */
export interface WatchProgress {
  checked: number;
  /** Matching mails so far, cumulative. */
  matches?: number;
  pending: number;
  more: boolean;
  through: number | null;
  problem: string | null;
  /** Up to five most recently judged mails; subject is external text, relevant is the judgement made then. */
  recent?: RecentMail[];
}

export interface RecentMail {
  id: string;
  subject: string;
  relevant: boolean;
}

export interface Watch {
  progress?: WatchProgress | null;
  id: string;
  item: string | null;
  thread: string;
  source: Record<string, unknown>;
  interval: number;
  status: string;
  due: number | null;
  created_at?: number;
}

/** A bot's definition. Names are lowercase latin; what the page calls it comes from crew.ts. */
export interface Bot {
  /** Who thinks for it. Codex always runs on a computer. */
  harness: "dqx" | "codex";
  computer: string | null;
  name: string;
  persona: string;
  model: string;
  tools: string[];
  memory: string;
  hosts: string[];
  /** A name in the owner's words. The page does not write it yet: names it gives live in the persona (crew.ts). */
  label: string | null;
  /** A built-in portrait by key (crew.ts FACES), or null for the bot's own. */
  face: string | null;
}

export interface Computer {
  /** `d-…`, made from the computer's key. */
  id: string;
  /** What the computer called itself when it paired. Its own words, not the owner's. */
  name: string;
  /** Connected, and has reported what it can do since. */
  online: boolean;
  paired_at: number;
  /** From the last report, which may be old while it is offline. */
  tools: string[];
  /** `codex` says whether the Codex program was found there, not whether it is logged in; `hint` says how to set it up when it was not. */
  runners: { id: string; available: boolean; hint: string }[];
}

/** Which bot a thread belongs to. A delegated task runs in a thread of kind `child`. */
export interface Thread {
  session: string;
  id: string;
  bot: string;
  parent: string | null;
  kind: string;
  created_at: number;
}

export interface Group {
  session: string;
  members: string[];
  /** Answers when the owner names nobody. */
  default: string;
}

/** One line of the group's public timeline. */
export interface GroupMessage {
  id: string;
  /** "owner", or a bot's name. */
  speaker: string;
  text: string;
  hop: number;
  tainted: boolean;
}

/** Where the model stopped seeing the earlier conversation and got a summary instead. */
export interface Compaction {
  id: number;
  thread: string;
  turn: string;
  at: number;
  summary: string;
  tainted: boolean;
}

/** The bot's browser as the owner sees it during a handoff: a PNG in base64. */
export interface BrowserView {
  image: string;
  width: number;
  height: number;
}

export type BrowserInput = { action: "click"; x: number; y: number } | { action: "type"; text: string } | { action: "key"; key: BrowserKey };
export type BrowserKey = "Enter" | "Tab" | "Escape" | "Backspace" | "ArrowDown" | "ArrowUp";

export interface Memory {
  id: string;
  bot: string;
  kind: "fact" | "preference" | "feedback";
  text: string;
  source: { origin: "owner" | "external" };
  status: string;
  created_at: number;
  updated_at: number;
  /** When a temporary one stops counting, in seconds. Left out when it stays. */
  until?: number;
  /** The one situation it is about. Left out when it always holds. */
  applies?: string;
}

/** A message the owner looks at before erasing the memory it is about. */
export interface ErasedMessage {
  turn: string;
  at: number;
  role: "user" | "assistant";
  text: string;
}

/** What erasing a memory for good would remove, read before it happens. */
export interface Erasure {
  memories: string[];
  messages: ErasedMessage[];
  /** Later answers that had read it and may have put it in other words. */
  mentions: ErasedMessage[];
  /** The owner's own files that hold it. DQX leaves those alone. */
  files: string[];
}

export interface Erased {
  memories: number;
  records: number;
  left: { tables: string[]; files: string[] };
}

/** What the models cost on one UTC day. */
export interface Usage {
  day: string;
  calls: number;
  cost_usd: number;
  limit_usd: number | null;
}

export interface Snapshot {
  cursor: number;
  messages: (Message & { at: number })[];
  turns: Turn[];
  interactions: Interaction[];
  tool_runs: ToolRun[];
  /** Calls the owner turned down or left past their deadline: a finished Turn's runs are gone, and its results only say is_error. */
  refused: { turn: string; call_id: string; how: "deny" | "expired" }[];
  items: Item[];
  plans?: Plan[];
  notifications: Notification[];
  timers: Timer[];
  watches: Watch[];
  bots: Bot[];
  threads: Thread[];
  group: Group | null;
  timeline: GroupMessage[];
  compactions: Compaction[];
}

/** Receipt of respond and cancel. It says the command was accepted, not that it took effect. */
export interface CommandReceipt {
  session: string;
  turn: string;
  kind: "steer" | "cancel" | "answer";
  request_id: string;
}

export type ItemAction = "pause" | "resume" | "close";

export interface Answer {
  /** `done` gives a browser back after a handoff. */
  decision: "approve" | "deny" | "happened" | "did_not_happen" | "done";
  note?: string;
}

export interface Event {
  id: number;
  session: string;
  thread: string;
  turn: string | null;
  type: string;
  at: number;
  data: Record<string, unknown>;
}

/** A preview frame: shown while connected, never stored, never replayed. */
export interface Delta {
  turn: string;
  run: number;
  /** Position within one model call, from 0. A jump means frames were dropped. */
  seq: number;
  text: string;
}

export interface ApiError {
  code: string;
  message: string;
}

export interface SubmitReceipt {
  turn: Turn;
  converted?: "steer";
}
