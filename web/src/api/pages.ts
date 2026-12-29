// Section 12 of docs/CONTRACT.md: a job whose result is a page the owner can work on.

export type Kind = "choice" | "checklist" | "timeline" | "draft" | "note" | "table";

export interface Row {
  id: string;
  label: string;
  text: string;
  tag: string;
  refs: { source: string; quote: string }[];
  selected: boolean;
  done: boolean;
  /** The owner's own wording: DQX only suggests from here on. */
  locked: boolean;
  suggestion?: string;
  amount?: number;
  unit?: string;
}

export interface Section {
  id: string;
  kind: Kind;
  title: string;
  rows: Row[];
  /** Why a draft should be read again before it is sent. */
  attention?: string[];
}

/** What the last version changed. An id is a row's, or @title, @summary, @section:<id>. */
export interface Change {
  id: string;
  title: string;
  before: string;
  after: string;
  kind: "added" | "changed" | "removed" | "conflict";
}

/**
 * A task's source as the server shows it. A file is only named here: its text stays on the
 * server (`dqx/app/pages/materials.py: public`), so it has no `text` or `url`.
 */
export type Source =
  | { id: string; type: "file"; name: string; ref: string; text?: undefined; url?: undefined; truncated?: undefined }
  | { id: string; type: "url" | "text" | "space"; name: string; text: string; url: string; truncated: boolean };

export type Attachment =
  | { type: "url"; url: string }
  | { type: "text"; name: string; text: string }
  | { type: "file"; ref: string }
  | { type: "space"; instance: string; name: string; row?: string };

/** A file the owner handed over. The server never reads a disk: whoever holds the original sends new versions. */
export interface StoredFile {
  ref: string;
  name: string;
  digest: string;
  updated_at: number;
  watched: boolean;
}

export interface Task {
  id: string;
  revision: number;
  edition: number;
  goal: string;
  title: string;
  summary: string;
  sections: Section[];
  sources: Source[];
  changes: Change[];
  headline: string;
  status: "queued" | "reading" | "writing" | "ready" | "error";
  error: string;
  watch: boolean;
  archived: boolean;
  unread: boolean;
  updated: number;
  checked: number | null;
}

export interface Edition {
  revision: number;
  edition: number;
  at: number;
  headline: string;
}

export interface NewTask {
  goal: string;
  sources: Attachment[];
  watch: boolean;
  /** 盯一行: the rule, tried on the sample that `stamp` names. */
  rule?: unknown;
  stamp?: string;
}

export type TaskAction =
  | { action: "choose" | "toggle" | "unlock" | "accept" | "keep" | "remove"; row: string }
  | { action: "edit"; row: string; label: string; text: string }
  | { action: "add"; section: string; label: string; text: string }
  | { action: "attach"; sources: Attachment[] }
  | { action: "detach"; source: string }
  | { action: "refine"; text: string }
  | { action: "watch"; enabled: boolean }
  | { action: "restore"; target: number }
  | { action: "refresh" | "retry" | "archive" | "reopen" | "seen" | "stop" }
  | ToolAction;

// The task page's tools. The page view carries these beside Task; the tools post to /pages/{id}/<tool>.

/** Fields of a page that only some tasks have. */
export interface TaskMore {
  /** Present only when the page settles shared expenses from the current sources. */
  split?: Split;
  team?: Team;
  /** Which of the owner's own wordings DQX keeps. */
  intro?: { lockTitle: boolean; lockSummary: boolean };
  due?: number | null;
}

/** Rows that change with a choice, declared by the page, never guessed. */
export interface RowLinks {
  affects?: string[];
  dependsOn?: string;
}

/** A record book handed to the task, or one entry of it. */
export interface SpaceSource {
  instance?: string;
  row?: string;
}

/** Amounts are in cents. */
export interface Split {
  cashier: string;
  unit: string;
  basis: string;
  source: string;
  sumWeight: string;
  total: number;
  expenses: string[];
  payments: string[];
  rows: { name: string; weight: string; paid: number; transfer: number; share: number; balance: number; task?: string }[];
  warnings: string[];
  review?: string[];
}

export interface Routine {
  name: string;
  timeZone: string;
  enabled: boolean;
  due: number | null;
  days?: number[];
  time?: string;
  prompt?: string;
}

export interface Team {
  lead: string;
  name: string;
  helpers: string[];
  mode: "page" | "answer";
  /** Helper name to the ids of the sources that helper may read. The lead reads all. */
  scope: Record<string, string[]>;
  routine?: Routine;
}

/** Page actions the tools send, beside TaskAction. */
export type ToolAction =
  | { action: "intro"; title: string; summary: string; lockTitle: boolean; lockSummary: boolean }
  | { action: "cadence"; days: number[]; time: string; timeZone: string; prompt: string }
  | { action: "routine"; enabled: boolean }
  | { action: "reconcile" };

/** A page's way of working without its content, as a file. */
export interface Recipe {
  format: "dqx-method-1";
  name: string;
  instructions: string;
  sections: Kind[];
}

/** A way of working the owner confirmed, offered again when a new goal matches. */
export interface Method {
  id: string;
  version: number;
  project: string;
  title: string;
  rule: string;
  when: string;
  except: string;
  example: string;
  active: boolean;
  at: number;
}

export interface NewTaskMore {
  team?: { mode: "page"; lead: string; helpers: string[]; scope: Record<string, number[]> };
  method?: { id: string; version: number };
  recipe?: Recipe;
}

export type FileFormat = "ics" | "eml" | "xlsx";

export interface Handoff {
  format: FileFormat;
  filename: string;
  mime: string;
  notice: string;
  base64: string;
  preview: { title: string; rows: { label: string; text: string }[]; body?: string; to?: string; start?: string; end?: string; timezone?: string; start_utc?: string; end_utc?: string };
}

export interface CardOption {
  label: string;
  text: string;
  tag: string;
  /** What the recipient copies back, ending in a dqx- code. Empty on a plain note. */
  reply: string;
  lines: { label: string; text: string }[];
  amount?: number;
  unit?: string;
}

export interface Postcard {
  title: string;
  options: CardOption[];
}

export interface Picked {
  row: string;
  label: string;
  selected: boolean;
  changes: Change[];
}

export interface Destinations {
  version: number;
  kind: string;
  targets: { id: string; title: string; hint: string }[];
  history: { title: string; label: string; at: number; version: number }[];
}

export interface Appended {
  title: string;
  label: string;
  text: string;
}
