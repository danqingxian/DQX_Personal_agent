import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { Rejected } from "../api/errors";
import type { NewTask, Source, Task } from "../api/pages";
import { Icon } from "../components/Icon";
import { formatTime } from "../state/describe";
import { useTasks, type Store } from "../state/store";
import { explain, taskLine } from "../state/tasks";
import { Page } from "./Page";
import type { Go } from "./Shell";
import "../styles/records.css";

// The owner's record books: small third-party apps (go-bot spaces) that run in a sandboxed frame.
// The frame never talks to the server. It asks this page through one MessagePort, and this page
// reads and writes with the owner's token, for the one book it opened.

/** The demo has no server, so there is no app to embed. */
const DEMO = import.meta.env.VITE_MOCK === "1";

export type Catalog = { id: string; title: string; summary: string };
export type Instance = { id: string; kind: string; title: string; version: number; updated: number };
export type Library = { catalog: Catalog[]; instances: Instance[] };
type Saved = { version: number; value: Record<string, unknown> };
type Summary = { name: string; text: string; truncated: boolean };
type View = { id: string; kind: string; title: string; version: number; summary: string; rows: ViewRow[] };

/** One selectable row of a book, as the server reads it out of the app's own data. */
export type ViewRow = {
  id: string;
  date: string;
  title: string;
  summary: string;
  text: string;
  trip?: string;
  destination?: string;
  planned?: number;
  lines?: string[];
  cents?: number;
  direction?: "expense" | "income";
  category?: string;
  start?: string;
  checks?: string[];
};

export type Kind = "habit" | "money" | "travel" | "other";

export function kindOf(kind: string): Kind {
  if (kind === "habit-tracker") return "habit";
  if (kind === "money-desk") return "money";
  if (kind === "travel-journal") return "travel";
  return "other";
}

export const ICON: Record<Kind, string> = { habit: "calendar", money: "book", travel: "globe", other: "file" };

/** What one row is called when the owner picks it: [点一…, 看这一…]. */
const UNIT: Record<Kind, [string, string]> = { travel: ["天", "天"], habit: ["个习惯", "个"], money: ["笔", "笔"], other: ["条", "条"] };

const EXAMPLES: Record<Kind, string[]> = {
  habit: ["看看这两周哪个习惯最容易断，帮我想个更容易坚持的做法。", "按我现在的记录，帮我排一份下周每天的小目标。"],
  money: ["这个月钱主要花在哪几类，哪一笔可以省下来？", "照现在的节奏，帮我估一下月底还剩多少。"],
  travel: ["把这次旅行整理成一页给家人看的小结，带上每天去了哪。", "按我记的花销，算算每人该分摊多少。"],
  other: ["帮我看看这里记了什么，有什么值得留意的。"],
};

const ROW_EXAMPLES: Record<Kind, string> = {
  habit: "这个习惯最近容易断，帮我想个更容易做到的办法。",
  money: "这一笔值不值，下次同样的花销怎么省一点？",
  travel: "帮我把这一天排得松一点，留出吃饭和休息的时间。",
  other: "帮我看看这一条，有什么要注意的。",
};

const SHOWN = 6;
const at = (id: string) => `/spaces/${encodeURIComponent(id)}`;

/** The server's own words when it refused; anything else was the connection. */
export function say(error: unknown): string {
  return error instanceof Rejected ? error.error.message : "没连上 DQX，过一会儿再试。";
}

const isConflict = (error: unknown) => error instanceof Rejected && error.status === 409;

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/* ---- dates: local calendar days, written YYYY-MM-DD ---------------------------- */

const WEEK = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

export function dayKey(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function parseDay(s: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return Number.isNaN(d.getTime()) ? null : d;
}

export function shiftDay(s: string, n: number): string {
  const d = parseDay(s);
  if (!d) return s;
  d.setDate(d.getDate() + n);
  return dayKey(d);
}

export function dayLabel(s: string, withWeek = true): string {
  const d = parseDay(s);
  if (!d) return s || "没有日期";
  const year = d.getFullYear() !== new Date().getFullYear() ? `${d.getFullYear()}年` : "";
  const md = `${year}${d.getMonth() + 1}月${d.getDate()}日`;
  return withWeek ? `${md} ${WEEK[d.getDay()]}` : md;
}

function weekOf(s: string): string {
  const d = parseDay(s);
  return d ? (WEEK[d.getDay()] ?? "") : "";
}

/* ---- money ---------------------------------------------------------------------- */

type Entry = ViewRow & { cents: number; direction: "expense" | "income" };

/** Only whole positive cents with a clear direction count towards a total. */
export function counted(r: ViewRow): r is Entry {
  return typeof r.cents === "number" && Number.isInteger(r.cents) && r.cents > 0 && (r.direction === "expense" || r.direction === "income");
}

export function yuan(cents: number): string {
  const a = Math.abs(cents);
  return `${cents < 0 ? "-" : ""}¥${Math.floor(a / 100).toLocaleString("zh-CN")}.${String(a % 100).padStart(2, "0")}`;
}

const signed = (r: Entry) => (r.direction === "income" ? "+" : "-") + yuan(r.cents);

export function tally(rows: ViewRow[]): { out: number; inc: number; loose: number; groups: { name: string; cents: number; n: number }[] } {
  const sure = rows.filter(counted);
  const groups = new Map<string, { cents: number; n: number }>();
  let out = 0;
  let inc = 0;
  for (const r of sure) {
    if (r.direction === "income") {
      inc += r.cents;
      continue;
    }
    out += r.cents;
    const name = r.category?.trim() || r.title.trim() || "没写名称";
    const g = groups.get(name) ?? { cents: 0, n: 0 };
    groups.set(name, { cents: g.cents + r.cents, n: g.n + 1 });
  }
  const list = [...groups].map(([name, g]) => ({ name, ...g })).sort((a, b) => b.cents - a.cents);
  return { out, inc, loose: rows.length - sure.length, groups: list };
}

const share = (part: number, whole: number) => (whole ? Math.round((part / whole) * 100) : 0);

function monthLabel(m: string): string {
  const [y, mo] = m.split("-");
  if (!y || !mo) return m;
  return (Number(y) === new Date().getFullYear() ? "" : `${y}年`) + `${Number(mo)}月`;
}

/* ---- trips and habits ------------------------------------------------------------- */

export type Trip = { id: string; name: string; first: string; last: string; days: ViewRow[] };

const isFree = (r: ViewRow) => r.planned === 0;

/** Days of one trip share the id before the last colon. */
export function tripsOf(rows: ViewRow[]): Trip[] {
  const map = new Map<string, ViewRow[]>();
  for (const r of rows) {
    const i = r.id.lastIndexOf(":");
    const key = i > 0 ? r.id.slice(0, i) : r.id;
    map.set(key, [...(map.get(key) ?? []), r]);
  }
  return [...map]
    .map(([id, list]) => {
      const days = [...list].sort((a, b) => a.date.localeCompare(b.date));
      const first = days[0]?.date ?? "";
      const name = [days[0]?.trip, days[0]?.destination].filter(Boolean).join(" · ") || `${dayLabel(first, false)}出发`;
      return { id, name, first, last: days.at(-1)?.date ?? "", days };
    })
    .sort((a, b) => b.first.localeCompare(a.first));
}

/** The trip under way, else the next one, else the latest. */
export function currentTrip(trips: Trip[], today: string): Trip | undefined {
  return trips.find((t) => t.first <= today && today <= t.last) ?? [...trips].reverse().find((t) => t.first > today) ?? trips[0];
}

export function habitNumbers(checks: string[], today: string): { streak: number; in30: number; total: number; done: boolean } {
  const set = new Set(checks);
  let day = set.has(today) ? today : shiftDay(today, -1);
  let streak = 0;
  while (set.has(day) && streak < 3660) {
    streak += 1;
    day = shiftDay(day, -1);
  }
  const from = shiftDay(today, -29);
  const in30 = [...set].filter((d) => d >= from && d <= today).length;
  return { streak, in30, total: set.size, done: set.has(today) };
}

/* ---- what is said of a book and its rows ------------------------------------------- */

/** Two short lines under a book on the shelf, from fields the view really has. */
export function briefLines(kind: Kind, rows: ViewRow[], today: string): string[] {
  if (rows.length === 0) return ["还没有记录"];
  const when = (d: string) => (d === today ? "今天" : dayLabel(d, false));
  if (kind === "money") return rows.slice(0, 2).map((r) => [when(r.date), r.title || "没写名称", counted(r) ? signed(r) : ""].filter(Boolean).join("  "));
  if (kind === "habit") {
    const miss = rows.filter((r) => !r.checks?.includes(today)).map((r) => r.title);
    const lines = [`今天打卡 ${rows.length - miss.length} / ${rows.length}`];
    if (miss.length) lines.push(`还没打：${miss.slice(0, 3).join("、")}`);
    return lines;
  }
  if (kind === "travel") {
    const sorted = [...rows].sort((a, b) => a.date.localeCompare(b.date));
    const next = sorted.find((r) => r.date >= today);
    const free = rows.filter(isFree).length;
    const lines: string[] = [];
    if (next) lines.push(`${next.date === today ? "今天" : dayLabel(next.date)}  ${isFree(next) ? "还没安排" : next.summary || next.title}`);
    else if (sorted.length) lines.push(`最后一天 ${dayLabel(sorted[sorted.length - 1]?.date ?? "")}`);
    if (free) lines.push(`${free} 天还没安排`);
    return lines;
  }
  return rows.slice(0, 2).map((r) => `${dayLabel(r.date, false)}  ${r.title}`);
}

/** How a picked row is named to the owner and in the task's source. */
export function rowName(kind: Kind, r: ViewRow): string {
  if (kind === "travel") return `${dayLabel(r.date)}${r.trip ? ` · ${r.trip}` : ""}`;
  if (kind === "money") return `${dayLabel(r.date, false)} ${r.title || "没写名称"}${counted(r) ? ` ${signed(r)}` : ""}`;
  return r.title || dayLabel(r.date, false);
}

function hit(r: ViewRow, q: string): boolean {
  return !q || `${r.title} ${r.summary} ${r.text} ${r.date}`.toLowerCase().includes(q);
}

/* ---- tasks that follow a book ------------------------------------------------------- */

export type Linked = { task: Task; rows: string[]; whole: boolean };

/** The server sends a space source's instance and row; the Source type does not name them. */
function spaceOf(source: Source): { instance: string; row: string } | null {
  if (source.type !== "space") return null;
  const { instance, row } = source as Source & { instance?: unknown; row?: unknown };
  return typeof instance === "string" ? { instance, row: typeof row === "string" ? row : "" } : null;
}

export function linksOf(tasks: Task[], instance: string): Linked[] {
  const out: Linked[] = [];
  for (const task of tasks) {
    if (task.archived) continue;
    const hits = task.sources.flatMap((s) => spaceOf(s) ?? []).filter((s) => s.instance === instance);
    if (hits.length === 0) continue;
    out.push({ task, rows: hits.flatMap((h) => (h.row ? [h.row] : [])), whole: hits.some((h) => !h.row) });
  }
  return out.sort((a, b) => b.task.updated - a.task.updated);
}

/** A row the owner picked to show DQX. */
type Focus = { id: string; title: string };

export function spaceSource(instance: string, book: string, row: Focus | null): NewTask["sources"][number] {
  const name = [...(row ? `${book} · ${row.title}` : book)].slice(0, 255).join("");
  return row ? { type: "space", instance, name, row: row.id } : { type: "space", instance, name };
}

/* ---- what an embedded app may ask ---------------------------------------------------- */

export type AppAsk =
  | { op: "read"; id: string | number }
  | { op: "write"; id: string | number; version: number; value: Record<string, unknown> }
  | { op: "bad"; id: string | number | null; why: string };

/** Anything but a well-formed read or write is refused without touching the server. */
export function parseAsk(data: unknown): AppAsk {
  const odd = "应用发来一条看不懂的消息，已忽略。";
  if (!isObject(data) || (typeof data.id !== "string" && typeof data.id !== "number")) return { op: "bad", id: null, why: odd };
  const { id, op, version, value } = data;
  if (op === "read") return { op, id };
  if (op !== "write") return { op: "bad", id, why: odd };
  if (typeof version !== "number" || !Number.isSafeInteger(version) || !isObject(value)) return { op: "bad", id, why: "应用要保存的内容格式不对，没有保存。" };
  return { op, id, version, value };
}

/* ---- reading ------------------------------------------------------------------------- */

type Load<T> = { s: "wait" } | { s: "ok"; v: T } | { s: "err"; text: string };

/** Reads a path again whenever `tick` moves; until the answer for this tick arrives it is waiting. */
export function useRead<T>(store: Store, path: string, tick: number): Load<T> {
  const key = `${path}#${tick}`;
  const [got, setGot] = useState<{ key: string; load: Load<T> } | null>(null);
  useEffect(() => {
    let live = true;
    store.call<T>("GET", path).then(
      (v) => {
        if (live) setGot({ key, load: { s: "ok", v } });
      },
      (error: unknown) => {
        if (live) setGot({ key, load: { s: "err", text: say(error) } });
      },
    );
    return () => {
      live = false;
    };
  }, [store, path, key]);
  return got?.key === key ? got.load : { s: "wait" };
}

/* ---- the screen ------------------------------------------------------------------------ */

/** The owner's small apps: money, habits, a travel journal. */
export function RecordsPage({ store, id, go, onMenu }: { store: Store; id: string | undefined; go: Go; onMenu: () => void }) {
  const [tick, setTick] = useState(0);
  const lib = useRead<Library>(store, "/spaces", tick);
  if (lib.s !== "ok") {
    return (
      <Page store={store} label="我的记录" onMenu={onMenu}>
        <h1>文档</h1>
        {lib.s === "wait" ? (
          <p className="sub rec-lede" aria-busy="true">
            正在翻开记录…
          </p>
        ) : (
          <div className="rec-alert is-bad" role="alert">
            <p>{lib.text}</p>
            <button className="btn btn-soft" onClick={() => setTick((n) => n + 1)}>
              再试一次
            </button>
          </div>
        )}
      </Page>
    );
  }
  const { catalog, instances } = lib.v;
  const inst = instances.find((x) => x.id === id);
  if (!inst) {
    return (
      <Page store={store} label="我的记录" onMenu={onMenu}>
        <h1>没找到这一本</h1>
        <p className="sub rec-lede">可能已经删掉了。</p>
        <button className="btn btn-soft rec-gap" onClick={() => go({ page: "records" })}>
          回到我的记录
        </button>
      </Page>
    );
  }
  return <Book store={store} inst={inst} app={catalog.find((c) => c.id === inst.kind)} go={go} onMenu={onMenu} />;
}

function Search({ value, set, label }: { value: string; set: (v: string) => void; label: string }) {
  return <input type="search" className="rec-search" placeholder={label} aria-label={label} value={value} onChange={(e) => set(e.target.value)} />;
}

const APP_LICENCE = `MIT License

Copyright (c) 2026 Go Harness contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.`;

/** Mirrors SOURCE.md beside each app in dqx/app/pages/spaces/assets/licenses/. */
const PARTS: { app: string; parts: string[] }[] = [
  { app: "记账工作台", parts: ["Phosphor Icons React 2.1.10：MIT，Phosphor Icons", "@fontsource/manrope 5.3.0：SIL Open Font License 1.1"] },
  { app: "习惯打卡", parts: ["@fontsource-variable/outfit 5.3.0：SIL Open Font License 1.1"] },
  { app: "旅行手帐", parts: ["@fontsource-variable/urbanist 5.3.0：SIL Open Font License 1.1"] },
];

export function Licences() {
  return (
    <details className="more rec-licence">
      <summary>这三个小应用的来源和许可</summary>
      <p>
        记账工作台、习惯打卡和旅行手帐由 Go Bot 项目的贡献者编写，以 MIT 许可发布。DQX 把它们装在隔开的框里运行，它们只能通过这一页读写你打开的那一本。三个应用都用到 React 和 React DOM
        19.3.1、Scheduler（MIT，Meta Platforms, Inc. and affiliates）、Lucide React 1.87.0（ISC，Lucide Icons and Contributors）和 @fontsource-variable/noto-sans-sc 5.3.1（SIL Open Font License 1.1）。
      </p>
      <ul>
        {PARTS.map((p) => (
          <li key={p.app}>
            {p.app}另带：{p.parts.join("；")}
          </li>
        ))}
      </ul>
      <p>每一份许可的全文随 DQX 的代码放在 dqx/app/pages/spaces/assets/licenses/。应用本身的许可如下：</p>
      <pre>{APP_LICENCE}</pre>
    </details>
  );
}

/* ---- one book ---------------------------------------------------------------------------- */

type RowsProps = { rows: ViewRow[]; picked: string; linked: Map<string, number>; pick: (r: ViewRow) => void };

function Book({ store, inst, app, go, onMenu }: { store: Store; inst: Instance; app: Catalog | undefined; go: Go; onMenu: () => void }) {
  const kind = kindOf(inst.kind);
  const name = inst.title || app?.title || "小应用";
  const [tick, setTick] = useState(0);
  const view = useRead<View>(store, `${at(inst.id)}/view`, tick);
  // A book that was never saved has nothing to read yet: it opens on the app.
  const [editing, setEditing] = useState(inst.version === 0);
  const [ask, setAsk] = useState<{ focus: Focus | null } | null>(null);
  const { list } = useTasks(store);
  const close = useCallback(() => setAsk(null), []);

  if (editing) {
    return (
      <Host
        store={store}
        inst={inst}
        name={name}
        kind={kind}
        go={go}
        onMenu={onMenu}
        onDone={() => {
          setEditing(false);
          setTick((n) => n + 1);
        }}
      />
    );
  }

  const rows = view.s === "ok" ? view.v.rows : [];
  const links = linksOf(list, inst.id);
  const linked = new Map<string, number>();
  for (const l of links) for (const r of l.rows) linked.set(r, (linked.get(r) ?? 0) + 1);
  const titleOfRow = (id: string) => {
    const r = rows.find((x) => x.id === id);
    return r ? rowName(kind, r) : "其中一条";
  };
  const props: RowsProps = { rows, picked: ask?.focus?.id ?? "", linked, pick: (r) => setAsk({ focus: { id: r.id, title: rowName(kind, r) } }) };
  const [one, two] = UNIT[kind];

  return (
    <Page store={store} label={name} wide onMenu={onMenu}>
      <div className={`rec-split${ask ? " is-asking" : ""}`}>
        <article className="rec-main">
          <button className="link-btn" onClick={() => go({ page: "records" })}>
            我的记录
          </button>
          <h1>{view.s === "ok" && view.v.title ? view.v.title : name}</h1>
          <p className="sub">
            {app?.title ?? "小应用"}
            {view.s === "ok" && ` · 第 ${view.v.version} 版`}
          </p>
          {view.s === "ok" && view.v.summary && <p className="rec-summary">{view.v.summary}</p>}
          <div className="result-tools">
            <button className="btn btn-primary" aria-pressed={ask !== null && ask.focus === null} onClick={() => setAsk({ focus: null })}>
              <Icon name="sparkle" /> 请 DQX 看整本
            </button>
            <button className="btn btn-soft" onClick={() => setEditing(true)}>
              <Icon name="pencil" /> 编辑原始记录
            </button>
          </div>
          {rows.length > 0 && (
            <p className="sub rec-hint">
              点一{one}，可以只请 DQX 看这一{two}。
            </p>
          )}

          {links.length > 0 && (
            <section className="rec-section">
              <h2>在跟的事</h2>
              <ul className="plain task-list">
                {links.map((l) => (
                  <li key={l.task.id}>
                    <button onClick={() => go({ page: "task", id: l.task.id })}>
                      <span className="task-main">
                        <strong>{l.task.title || l.task.goal}</strong>
                        <span className={`sub tone-${taskLine(l.task).tone}`}>
                          {l.rows.length ? `只看 ${l.rows.map(titleOfRow).join("、")}` : "整本"} · {taskLine(l.task).text}
                        </span>
                      </span>
                      <time className="sub">{formatTime(l.task.updated)}</time>
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          )}

          <section className="rec-section">
            {view.s === "wait" ? (
              <p className="sub" aria-busy="true">
                正在读这一本…
              </p>
            ) : view.s === "err" ? (
              <div className="rec-alert is-bad" role="alert">
                <p>
                  <strong>这次没读到记录。</strong>
                  {view.text}
                </p>
                <button className="btn btn-soft" onClick={() => setTick((n) => n + 1)}>
                  再读一次
                </button>
              </div>
            ) : rows.length === 0 ? (
              <div className="rec-blank">
                <p>这一本还是空的。</p>
                <button className="btn btn-primary" onClick={() => setEditing(true)}>
                  新建第一笔记录
                </button>
              </div>
            ) : kind === "money" ? (
              <Ledger {...props} />
            ) : kind === "travel" ? (
              <Travel {...props} />
            ) : kind === "habit" ? (
              <Habits {...props} />
            ) : (
              <Plain {...props} />
            )}
          </section>
        </article>
        {ask && <Ask key={ask.focus?.id ?? ""} store={store} inst={inst} kind={kind} name={name} focus={ask.focus} go={go} close={close} />}
      </div>
    </Page>
  );
}

/* ---- the ledger ----------------------------------------------------------------------------- */

const PAGE = 40;

function Ledger({ rows, picked, linked, pick }: RowsProps) {
  const months = [...new Set(rows.map((r) => r.date.slice(0, 7)).filter((m) => /^\d{4}-\d{2}$/.test(m)))].sort().reverse();
  const [month, setMonth] = useState(months[0] ?? "all");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(PAGE);
  const id = useId();
  const inMonth = month === "all" ? rows : rows.filter((r) => r.date.startsWith(month));
  const { out, inc, loose, groups } = tally(inMonth);
  const top = groups.slice(0, 6);
  const rest = groups.slice(6).reduce((s, g) => s + g.cents, 0);
  const q = query.trim().toLowerCase();
  const shown = inMonth.filter((r) => hit(r, q));
  const days: { date: string; rows: ViewRow[] }[] = [];
  for (const r of shown.slice(0, limit)) {
    const last = days.at(-1);
    if (last && last.date === r.date) last.rows.push(r);
    else days.push({ date: r.date, rows: [r] });
  }
  const today = dayKey(new Date());
  const choose = (m: string) => {
    setMonth(m);
    setLimit(PAGE);
  };

  return (
    <div className="lg">
      <div className="lg-months" role="group" aria-label="看哪个月">
        {months.slice(0, 12).map((m) => (
          <button key={m} aria-pressed={month === m} onClick={() => choose(m)}>
            {monthLabel(m)}
          </button>
        ))}
        <button aria-pressed={month === "all"} onClick={() => choose("all")}>
          全部
        </button>
      </div>

      <section className="lg-sum" aria-label={month === "all" ? "全部合计" : `${monthLabel(month)}合计`}>
        <div className="lg-fig">
          <span>支出</span>
          <strong>{yuan(out)}</strong>
        </div>
        <div className="lg-fig is-in">
          <span>收入</span>
          <strong>{yuan(inc)}</strong>
        </div>
        <div className="lg-fig">
          <span>收入减支出</span>
          <strong>{yuan(inc - out)}</strong>
        </div>
        <p className="lg-fine">
          共 {inMonth.length} 笔{loose ? `，其中 ${loose} 笔没有金额或收支方向，没算进合计` : ""}
        </p>
      </section>

      {top.length > 0 && (
        <section aria-labelledby={`${id}c`}>
          <h3 id={`${id}c`} className="lg-h">
            支出按类别合计
          </h3>
          <ul className="plain lg-cats">
            {top.map((g) => (
              <li key={g.name}>
                <span className="lg-cat-t" title={g.name}>
                  {g.name}
                </span>
                <span className="lg-bar" aria-hidden="true">
                  <i style={{ width: `${Math.max(3, share(g.cents, out))}%` }} />
                </span>
                <span className="lg-cat-n">{g.n} 笔</span>
                <span className="lg-cat-v">{yuan(g.cents)}</span>
                <span className="lg-cat-p">{share(g.cents, out)}%</span>
              </li>
            ))}
            {rest > 0 && (
              <li className="is-rest">
                <span className="lg-cat-t">其余 {groups.length - top.length} 类</span>
                <span className="lg-bar" aria-hidden="true">
                  <i style={{ width: `${Math.max(3, share(rest, out))}%` }} />
                </span>
                <span className="lg-cat-n" />
                <span className="lg-cat-v">{yuan(rest)}</span>
                <span className="lg-cat-p">{share(rest, out)}%</span>
              </li>
            )}
          </ul>
        </section>
      )}

      <section aria-labelledby={`${id}l`}>
        <div className="lg-listhead">
          <h3 id={`${id}l`} className="lg-h">
            每一笔 <small>新的在上</small>
          </h3>
          {inMonth.length > 8 && (
            <Search
              value={query}
              set={(v) => {
                setQuery(v);
                setLimit(PAGE);
              }}
              label="找一笔"
            />
          )}
        </div>
        {shown.length === 0 && <p className="sub">{q ? `没有找到「${query.trim()}」。` : "这个月还没有记账。"}</p>}
        {days.map((d) => {
          const spent = d.rows.filter(counted).reduce((s, r) => s + (r.direction === "expense" ? r.cents : 0), 0);
          return (
            <div key={d.date} className="lg-day">
              <div className="lg-day-h">
                <span>{d.date === today ? "今天" : dayLabel(d.date)}</span>
                {spent > 0 && <span>支出 {yuan(spent)}</span>}
              </div>
              <ul className="plain rec-rows">
                {d.rows.map((r) => (
                  <li key={r.id}>
                    <button className="rec-row" aria-pressed={picked === r.id} onClick={() => pick(r)}>
                      <span className="rec-row-body">
                        <span className="rec-row-t">{r.title || "没写名称"}</span>
                        {r.summary && <span className="rec-row-s">{r.summary}</span>}
                      </span>
                      <Following n={linked.get(r.id) ?? 0} />
                      <span className={`lg-amt${counted(r) ? (r.direction === "income" ? " is-in" : "") : " is-none"}`}>{counted(r) ? signed(r) : "没有金额"}</span>
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          );
        })}
        {shown.length > limit && (
          <button className="btn btn-quiet rec-more" onClick={() => setLimit((n) => n + PAGE)}>
            再显示 {Math.min(PAGE, shown.length - limit)} 笔 · 还有 {shown.length - limit} 笔
          </button>
        )}
      </section>
    </div>
  );
}

function Following({ n }: { n: number }) {
  return n > 0 ? <span className="rec-tag">在跟 {n}</span> : null;
}

/* ---- trips: each trip laid out day by day, free days included ---------------------------------- */

function Travel({ rows, picked, linked, pick }: RowsProps) {
  const today = dayKey(new Date());
  const trips = tripsOf(rows);
  const [chosen, setChosen] = useState(() => currentTrip(trips, today)?.id ?? "");
  const [query, setQuery] = useState("");
  const dom = useId();
  const trip = trips.find((t) => t.id === chosen) ?? trips[0];
  if (!trip) return null;
  const q = query.trim().toLowerCase();
  const list = q ? trips.filter((t) => t.name.toLowerCase().includes(q) || t.days.some((d) => hit(d, q))) : trips;
  const free = trip.days.filter(isFree).length;

  return (
    <div className="tv">
      {trips.length > 1 && (
        <div>
          <div className="section-head">
            <h2>{trips.length} 段旅程</h2>
            {trips.length > 5 && <Search value={query} set={setQuery} label="找一段旅程" />}
          </div>
          <div className="tv-tabs" role="group" aria-label="选一段旅程">
            {list.map((t) => (
              <button key={t.id} aria-pressed={t.id === trip.id} onClick={() => setChosen(t.id)}>
                <strong>{t.name}</strong>
                <span className="sub">
                  {dayLabel(t.first, false)} – {dayLabel(t.last, false)}
                </span>
              </button>
            ))}
            {list.length === 0 && <p className="sub">没有找到「{query.trim()}」。</p>}
          </div>
        </div>
      )}

      <section aria-labelledby={dom}>
        <h2 id={dom} className="tv-name">
          {trip.name}
        </h2>
        <p className="sub">
          {dayLabel(trip.first)} – {dayLabel(trip.last)}
        </p>
        <ul className="plain tv-stats">
          <li>
            <strong>{trip.days.length}</strong> 天
          </li>
          <li>
            <strong>{trip.days.length - free}</strong> 天已安排
          </li>
          <li className={free ? "is-free" : ""}>
            <strong>{free}</strong> 天未安排
          </li>
        </ul>
        <div className="tv-strip" role="group" aria-label="跳到某一天">
          {trip.days.map((d, i) => (
            <button
              key={d.id}
              className={`${isFree(d) ? "is-free" : ""}${d.date === today ? " is-today" : ""}`}
              aria-label={`第 ${i + 1} 天 ${dayLabel(d.date)}${isFree(d) ? " 未安排" : ""}`}
              onClick={() => document.getElementById(dom + d.id)?.scrollIntoView({ block: "center" })}
            >
              {i + 1}
            </button>
          ))}
        </div>

        <ol className="plain tv-line">
          {trip.days.map((d, i) => {
            const empty = isFree(d);
            return (
              <li key={d.id} id={dom + d.id} className={`tv-day${empty ? " is-free" : ""}${d.date === today ? " is-today" : ""}`}>
                <span className="tv-when">
                  <span className="sub">第 {i + 1} 天</span>
                  <strong>{dayLabel(d.date, false)}</strong>
                  <span className="sub tv-week">{d.date === today ? "今天" : weekOf(d.date)}</span>
                </span>
                <span className="tv-pin" aria-hidden="true" />
                <button className="tv-card" aria-pressed={picked === d.id} onClick={() => pick(d)}>
                  {empty && (
                    <>
                      <span className="tv-card-t is-free">这天还没安排</span>
                      <span className="tv-card-go">请 DQX 帮排这一天</span>
                    </>
                  )}
                  {d.lines?.map((line, j) => (
                    <span key={j} className={j === 0 && !empty ? "tv-card-t" : "tv-card-s"}>
                      {line}
                    </span>
                  ))}
                  <Following n={linked.get(d.id) ?? 0} />
                </button>
              </li>
            );
          })}
        </ol>
      </section>
    </div>
  );
}

/* ---- habits: the last 7 days, and a calendar of the last 12 weeks -------------------------------- */

const WEEKS = 12;

function Habits({ rows, picked, linked, pick }: RowsProps) {
  const today = dayKey(new Date());
  const [query, setQuery] = useState("");
  const [all, setAll] = useState(false);
  const week = Array.from({ length: 7 }, (_, i) => shiftDay(today, i - 6));
  const sets = new Map(rows.map((r) => [r.id, new Set(r.checks ?? [])]));
  const doneToday = rows.filter((r) => sets.get(r.id)?.has(today)).length;
  const offset = ((parseDay(today)?.getDay() ?? 1) + 6) % 7;
  const gridStart = shiftDay(today, -offset - 7 * (WEEKS - 1));
  const q = query.trim().toLowerCase();
  const found = rows.filter((r) => hit(r, q));
  const shown = all || q ? found : found.slice(0, SHOWN);

  return (
    <div className="hv">
      <section className="hv-week" aria-label="最近 7 天">
        <div className="section-head">
          <h2>最近 7 天</h2>
          <span className="sub">
            今天打卡 <strong className="hv-today">{doneToday}</strong> / {rows.length}
          </span>
        </div>
        <ol className="plain hv-days">
          {week.map((d) => {
            const n = rows.filter((r) => sets.get(r.id)?.has(d)).length;
            return (
              <li key={d} className={`${d === today ? "is-today" : ""}${rows.length > 0 && n === rows.length ? " is-full" : ""}`}>
                <span className="sub">{d === today ? "今天" : weekOf(d)}</span>
                <span className="hv-ring" style={{ "--p": rows.length ? n / rows.length : 0 } as CSSProperties} aria-hidden="true" />
                <span className="hv-cnt">
                  {n}/{rows.length}
                </span>
              </li>
            );
          })}
        </ol>
      </section>

      <div className="section-head">
        <h2>{rows.length} 个习惯</h2>
        {rows.length > SHOWN && <Search value={query} set={setQuery} label="找一个习惯" />}
      </div>
      {found.length === 0 && <p className="sub">没有找到「{query.trim()}」。</p>}
      <ul className="plain hv-list">
        {shown.map((r) => {
          const set = sets.get(r.id) ?? new Set<string>();
          const nums = habitNumbers(r.checks ?? [], today);
          const start = r.start ?? "";
          const inGrid = [...set].filter((x) => x >= gridStart && x <= today).length;
          return (
            <li key={r.id}>
              <button className="hv-card" aria-pressed={picked === r.id} onClick={() => pick(r)}>
                <span className="hv-card-h">
                  <strong>{r.title || "没写名称的习惯"}</strong>
                  <span className={nums.done ? "hv-ok" : "sub"}>{nums.done ? "今天已打卡" : "今天还没打"}</span>
                  <Following n={linked.get(r.id) ?? 0} />
                </span>
                {r.summary && <span className="sub">{r.summary}</span>}
                <span className="hv-nums">
                  <span>
                    <strong>{nums.streak}</strong> 天连续
                  </span>
                  <span>
                    近 30 天 <strong>{nums.in30}</strong> 次
                  </span>
                  <span>
                    共 <strong>{nums.total}</strong> 次
                  </span>
                  {start && <span>{dayLabel(start, false)}开始</span>}
                </span>
                <span className="hv-7" aria-hidden="true">
                  {week.map((w) => (
                    <i key={w} className={set.has(w) ? "is-on" : ""} />
                  ))}
                </span>
                <span className="hv-heat" role="img" aria-label={`近 ${WEEKS} 周打卡 ${inGrid} 天`}>
                  {Array.from({ length: WEEKS }, (_, c) => (
                    <span key={c} className="hv-col">
                      {Array.from({ length: 7 }, (_, d) => {
                        const day = shiftDay(gridStart, c * 7 + d);
                        const state = day > today ? "is-future" : start && day < start ? "is-before" : set.has(day) ? "is-on" : "";
                        return <i key={day} className={`${state}${day === today ? " is-today" : ""}`} title={dayLabel(day, false)} />;
                      })}
                    </span>
                  ))}
                </span>
              </button>
            </li>
          );
        })}
      </ul>
      {!q && found.length > SHOWN && (
        <button className="btn btn-quiet rec-more" onClick={() => setAll(!all)} aria-expanded={all}>
          {all ? "收起" : `显示全部 ${found.length} 个`}
        </button>
      )}
    </div>
  );
}

/* ---- any other app: one row per entry ------------------------------------------------------------- */

function Plain({ rows, picked, linked, pick }: RowsProps) {
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(30);
  const q = query.trim().toLowerCase();
  const found = rows.filter((r) => hit(r, q));
  return (
    <div>
      <div className="section-head">
        <h2>{rows.length} 条</h2>
        {rows.length > 8 && (
          <Search
            value={query}
            set={(v) => {
              setQuery(v);
              setLimit(30);
            }}
            label="找一条"
          />
        )}
      </div>
      {found.length === 0 && <p className="sub">没有找到「{query.trim()}」。</p>}
      <ul className="plain rec-rows">
        {found.slice(0, limit).map((r) => (
          <li key={r.id}>
            <button className="rec-row" aria-pressed={picked === r.id} onClick={() => pick(r)}>
              <span className="rec-row-body">
                <span className="rec-row-t">{r.title || "没有标题"}</span>
                {r.summary && <span className="rec-row-s">{r.summary}</span>}
              </span>
              <Following n={linked.get(r.id) ?? 0} />
              <span className="sub">{dayLabel(r.date, false)}</span>
            </button>
          </li>
        ))}
      </ul>
      {found.length > limit && (
        <button className="btn btn-quiet rec-more" onClick={() => setLimit((n) => n + 30)}>
          再显示一些 · 还有 {found.length - limit} 条
        </button>
      )}
    </div>
  );
}

/* ---- the app itself, in a sandboxed frame ------------------------------------------------------------ */

type SaveState = { s: "idle" } | { s: "saving" } | { s: "saved"; at: number; version: number } | { s: "failed"; text: string } | { s: "conflict" };
type Reply = { id: string | number; ok: true; version: number; value: Record<string, unknown> } | { id: string | number; ok: false; error: string };

const STALE = "其它窗口已更新，请重开最新版本";

function Host({ store, inst, name, kind, go, onMenu, onDone }: { store: Store; inst: Instance; name: string; kind: Kind; go: Go; onMenu: () => void; onDone: () => void }) {
  const frame = useRef<HTMLIFrameElement>(null);
  const port = useRef<MessagePort | null>(null);
  const chain = useRef<Promise<void>>(Promise.resolve());
  const locked = useRef(false);
  const [round, setRound] = useState(0);
  const [save, setSave] = useState<SaveState>({ s: "idle" });
  const [glitch, setGlitch] = useState("");
  const [asking, setAsking] = useState(false);
  const closeAsk = useCallback(() => setAsking(false), []);
  // The book comes from this closure only. Nothing the frame sends names a path or an id.
  const book = at(inst.id);

  useEffect(
    () => () => {
      port.current?.close();
      port.current = null;
    },
    [],
  );

  const send = (to: MessagePort, reply: Reply) => {
    if (port.current === to) to.postMessage(reply);
  };

  const write = async (to: MessagePort, ask: Extract<AppAsk, { op: "write" }>) => {
    if (locked.current) return send(to, { id: ask.id, ok: false, error: STALE });
    setSave({ s: "saving" });
    try {
      const got = await store.call<Saved>("POST", book, { request_id: crypto.randomUUID(), version: ask.version, value: ask.value });
      setSave({ s: "saved", at: Date.now() / 1000, version: got.version });
      send(to, { id: ask.id, ok: true, version: got.version, value: got.value });
    } catch (error) {
      const conflict = isConflict(error);
      if (conflict) locked.current = true;
      setSave(conflict ? { s: "conflict" } : { s: "failed", text: say(error) });
      send(to, { id: ask.id, ok: false, error: conflict ? STALE : say(error) });
    }
  };

  const handle = async (to: MessagePort, data: unknown) => {
    const ask = parseAsk(data);
    if (ask.op === "bad") {
      setGlitch(ask.why);
      if (ask.id !== null) send(to, { id: ask.id, ok: false, error: ask.why });
      return;
    }
    if (ask.op === "write") {
      // One write at a time, each after the last has answered, so none overwrites another.
      const run = chain.current.then(() => write(to, ask));
      chain.current = run.catch(() => undefined);
      return;
    }
    try {
      const got = await store.call<Saved>("GET", book);
      send(to, { id: ask.id, ok: true, version: got.version, value: got.value });
    } catch (error) {
      setGlitch(`读取没有成功：${say(error)}`);
      send(to, { id: ask.id, ok: false, error: say(error) });
    }
  };

  const connect = () => {
    const win = frame.current?.contentWindow;
    port.current?.close();
    port.current = null;
    if (!win) return;
    const channel = new MessageChannel();
    const mine = channel.port1;
    port.current = mine;
    mine.onmessage = (e: MessageEvent<unknown>) => {
      void handle(mine, e.data);
    };
    mine.onmessageerror = () => setGlitch("应用发来一条看不懂的消息，已忽略。");
    // The frame is sandboxed without its own origin, so "*" is the only target that reaches it. It gets the port and nothing else.
    win.postMessage({ type: "dqx.space.connect" }, "*", [channel.port2]);
  };

  const reopen = () => {
    locked.current = false;
    chain.current = Promise.resolve();
    port.current?.close();
    port.current = null;
    setSave({ s: "idle" });
    setGlitch("");
    setRound((n) => n + 1);
  };

  const status =
    save.s === "saving"
      ? { tone: "busy", text: "正在保存…" }
      : save.s === "saved"
        ? { tone: "ok", text: `已保存 · 第 ${save.version} 版 · ${formatTime(save.at)}` }
        : save.s === "idle"
          ? { tone: "", text: "改动会自动存进 DQX" }
          : { tone: "bad", text: "没有保存" };
  const lost = save.s === "failed" || save.s === "conflict";

  return (
    <Page store={store} label={name} wide onMenu={onMenu}>
      <div className="rec-host">
        <header className="rec-bar">
          {/* Leaving mid-save would drop that change. */}
          <button className="btn btn-soft" disabled={save.s === "saving"} onClick={onDone}>
            <Icon name="check" /> {save.s === "saving" ? "保存好就能回去" : lost ? "不保存，回到记录" : "改好了，回到记录"}
          </button>
          <span className={`rec-glyph is-${kind}`}>
            <Icon name={ICON[kind]} />
          </span>
          <h1 className="rec-bar-title" title={name}>
            {name}
          </h1>
          <span className={`rec-save tone-${status.tone}`} role="status" aria-live="polite">
            {status.text}
          </span>
          <button className="btn btn-soft" aria-expanded={asking} onClick={() => setAsking(!asking)}>
            <Icon name="sparkle" /> 请 DQX 一起看
          </button>
        </header>

        {save.s === "conflict" && (
          <div className="rec-alert is-bad" role="alert">
            <p>
              <strong>另一个窗口已经改过这里。为了不盖掉那边的内容，这次没有保存。</strong>
              重新打开会读到最新的内容，刚才这次改动需要再做一遍。
            </p>
            <button className="btn btn-primary" onClick={reopen}>
              重新打开最新版本
            </button>
          </div>
        )}
        {save.s === "failed" && (
          <div className="rec-alert is-bad" role="alert">
            <p>
              <strong>刚才的改动没有保存。</strong>
              {save.text}
            </p>
            <button className="btn btn-soft" onClick={reopen}>
              重新打开
            </button>
          </div>
        )}
        {glitch && (
          <div className="rec-alert" role="alert">
            <p>{glitch}</p>
            <button className="btn btn-quiet" onClick={() => setGlitch("")}>
              知道了
            </button>
          </div>
        )}

        <div className={`rec-stage${asking ? " is-asking" : ""}`}>
          {DEMO ? (
            <div className="rec-frame rec-demo">
              <p className="sub">演示版没有接上 DQX，打不开{name}。接上以后，这里就是应用本身，改动自动存进 DQX。</p>
            </div>
          ) : (
            <iframe
              key={round}
              ref={frame}
              className="rec-frame"
              title={name}
              src={`/spaces/${encodeURIComponent(inst.kind)}`}
              sandbox="allow-scripts allow-forms"
              referrerPolicy="no-referrer"
              onLoad={connect}
            />
          )}
          {asking && <Ask store={store} inst={inst} kind={kind} name={name} focus={null} go={go} close={closeAsk} />}
        </div>
      </div>
    </Page>
  );
}

/* ---- 请 DQX 一起看 ------------------------------------------------------------------------------------ */

function Ask({ store, inst, kind, name, focus, go, close }: { store: Store; inst: Instance; kind: Kind; name: string; focus: Focus | null; go: Go; close: () => void }) {
  // With a row picked, DQX sees only that row unless the owner widens it to the whole book.
  const [whole, setWhole] = useState(false);
  const [tick, setTick] = useState(0);
  const [goal, setGoal] = useState("");
  const [watch, setWatch] = useState(false);
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  const head = useId();
  const row = whole ? null : focus;
  const read = useRead<Summary>(store, row ? `${at(inst.id)}/summary/${encodeURIComponent(row.id)}` : `${at(inst.id)}/summary`, tick);
  const ready = read.s === "ok" && goal.trim() !== "" && !sending;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") close();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [close]);

  const start = async () => {
    if (!ready) return;
    setSending(true);
    setProblem("");
    try {
      const id = await store.tasks.create({ goal: goal.trim(), sources: [spaceSource(inst.id, name, row)], watch });
      go({ page: "task", id });
    } catch (error) {
      setProblem(explain(error));
      setSending(false);
    }
  };

  return (
    <aside className="rec-ask" aria-labelledby={head}>
      <div className="rec-ask-top">
        <h2 id={head}>请 DQX 一起看</h2>
        <button className="icon-btn" onClick={close} aria-label="关上">
          <Icon name="x" />
        </button>
      </div>

      {focus && (
        <div className="rec-scope" role="radiogroup" aria-label="给 DQX 看多少">
          <button role="radio" aria-checked={!whole} onClick={() => setWhole(false)}>
            <strong>只看这一条</strong>
            <span>{focus.title}</span>
          </button>
          <button role="radio" aria-checked={whole} onClick={() => setWhole(true)}>
            <strong>整本</strong>
            <span>{name}</span>
          </button>
        </div>
      )}

      <section>
        <div className="section-head">
          <h3>{row ? "DQX 只会看到这一条" : "DQX 会看到整本的内容"}</h3>
          <button className="btn btn-quiet" onClick={() => setTick((n) => n + 1)} disabled={read.s === "wait"}>
            重新读取
          </button>
        </div>
        {read.s === "wait" ? (
          <p className="sub" aria-busy="true">
            正在读取「{row ? row.title : name}」…
          </p>
        ) : read.s === "err" ? (
          <p className="card-state bad" role="alert">
            没有读到：{read.text}
          </p>
        ) : (
          <>
            <pre className="field-pre rec-preview" tabIndex={0} aria-label="会发给模型的内容">
              {read.v.text || "这里还没有记录。"}
            </pre>
            {read.v.truncated && <p className="sub">内容较多，只带上面这一段。</p>}
          </>
        )}
      </section>

      <label className="form-field">
        <span>想请 DQX 做什么</span>
        <textarea ref={box} rows={4} maxLength={5000} value={goal} placeholder={row ? "写一句关于这一条的事" : "写一句要 DQX 帮忙的事"} onChange={(e) => setGoal(e.target.value)} />
      </label>
      <ul className="plain examples" aria-label="可以这样问">
        {(row ? [ROW_EXAMPLES[kind]] : EXAMPLES[kind]).map((t) => (
          <li key={t}>
            <button
              onClick={() => {
                setGoal(t);
                box.current?.focus();
              }}
            >
              {t}
            </button>
          </li>
        ))}
      </ul>
      <label className="task-watch">
        <input type="checkbox" checked={watch} onChange={(e) => setWatch(e.target.checked)} />
        <span>{row ? "这一条变了，DQX 再读这一条，接着更新结果" : "这本有新记录时，DQX 接着读新的记录，更新结果"}</span>
      </label>
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
      <p className="sub">交给 DQX 后，上面这段内容会发给模型，DQX 把结果做成一页任务。</p>
      <button className="btn btn-primary" disabled={!ready} onClick={() => void start()}>
        {sending ? "正在交给 DQX…" : row ? "带这一条交给 DQX" : "带整本交给 DQX"}
      </button>
    </aside>
  );
}
