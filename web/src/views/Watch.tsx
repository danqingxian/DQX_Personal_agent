import { useEffect, useMemo, useState, type ReactNode } from "react";
import type { StoredFile, Task } from "../api/pages";
import { Attach, type Attached } from "../components/Attach";
import { Icon } from "../components/Icon";
import { base64, inApp } from "../host";
import { formatTime } from "../state/describe";
import { useTasks, type Store } from "../state/store";
import { explain } from "../state/tasks";
import { Page } from "./Page";
import type { Go } from "./Shell";
import "../styles/watch.css";
import { carryToNewTask } from "./Tasks";

// The rule format and the preview are dqx/app/pages/observer.py.

export type Kind = "change" | "appears" | "gte" | "lte";
/** `number` counts the numbers to the right of the needle, from 0. `threshold` is a decimal without units. */
export interface Rule {
  needle: string;
  kind: Kind;
  number: number;
  threshold: string;
}
export interface Reading {
  at: number;
  line: string;
  value: string | null;
  state: "normal" | "match" | "missing" | "ambiguous" | "different";
  alert: boolean;
  headline: string;
  edition: number;
}
/** The rule tried on one sample. `line`, `count` and `numbers` are there even when `error` is. */
export interface Check {
  line: string;
  numbers: string[];
  count: number;
  error: string;
  result: Reading | null;
}
/** One reading of a source. The server keeps it for 15 minutes under `stamp`. */
export interface Sample {
  stamp: string;
  at: number;
  name: string;
  text: string;
  truncated: boolean;
  url: string;
}
/** What a watch can follow. The server refuses pasted text: it never changes. */
export type WatchSource = { type: "url"; url: string } | { type: "file"; ref: string } | { type: "space"; instance: string; name: string };
/** GET /pages adds these to a watch's page; `due` is when it is next read. */
type Watched = Task & { observer: { rule: Rule; readings: Reading[] }; due?: number | null };
interface Got {
  source: WatchSource;
  sample: Sample;
  /** By this browser's clock, so a server clock that runs differently cannot keep the sample fresh. */
  readAt: number;
  /** Pasted text, kept as a file: nothing will ever send it a new version. */
  pasted: boolean;
}
interface Space {
  id: string;
  title: string;
  updated: number;
}
type Say = { tone: "ok" | "wait" | "warn"; text: string };

const NEA_URL = "https://api-open.data.gov.sg/v2/real-time/api/air-temperature";
const LICENCE_URL = "https://data.gov.sg/open-data-licence";
// The server forgets a sample after 15 minutes. Ask for a new one a little before.
const STALE = 14 * 60;
const KINDS: { kind: Kind; label: string }[] = [
  { kind: "change", label: "有变化" },
  { kind: "appears", label: "出现" },
  { kind: "gte", label: "涨到" },
  { kind: "lte", label: "降到" },
];

export function clip(s: string, n: number): string {
  const t = s.trim();
  return t.length > n ? `${t.slice(0, n - 1)}…` : t;
}

export function isNum(s: string): boolean {
  return /^-?\d+(?:\.\d+)?$/.test(s.trim());
}

function isNumeric(kind: Kind): boolean {
  return kind === "gte" || kind === "lte";
}

export function linesOf(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
}

/**
 * For a clicked line: a word found in no other line, else two words in a row, else the shortest start of
 * the line that no other line has. A start keeps the numbers to its right, which a numeric rule reads.
 */
export function pickNeedle(line: string, lines: string[]): string {
  const once = (s: string) => lines.filter((l) => l.includes(s)).length === 1;
  const text = line.trim();
  const tokens = text
    .split(/[\s,，:：;；|"'{}[\]()（）=<>·]+/)
    .map((t) => t.trim())
    .filter((t) => t.length >= 2 && !/^[-+\d.,:%/°]+$/.test(t));
  const word = tokens.find(once);
  if (word) return word.slice(0, 40);
  for (let i = 0; i + 1 < tokens.length; i++) {
    const pair = `${tokens[i] ?? ""} ${tokens[i + 1] ?? ""}`;
    if (text.includes(pair) && once(pair)) return pair.slice(0, 40);
  }
  for (const end of text.matchAll(/\S+/g)) {
    const start = text.slice(0, end.index + end[0].length);
    if (start.length > 40) break;
    if (once(start)) return start;
  }
  return text.slice(0, 40);
}

export function suggestTitle(rule: Rule): string {
  const n = clip(rule.needle, 24) || "这一行";
  const t = rule.threshold.trim() || "…";
  if (rule.kind === "change") return `${n} 有变化`;
  if (rule.kind === "appears") return `${n} 出现`;
  return rule.kind === "gte" ? `${n} 到 ${t} 以上` : `${n} 到 ${t} 以下`;
}

export function ruleSentence(rule: Rule): string {
  const n = `「${clip(rule.needle, 24)}」`;
  if (rule.kind === "change") return `含${n}的那一行一有变化就提醒`;
  if (rule.kind === "appears") return `出现含${n}的行时提醒`;
  const which = rule.number > 0 ? `后面第 ${rule.number + 1} 个数` : "后面的数";
  return `${n}${which}到 ${rule.threshold} ${rule.kind === "gte" ? "或以上" : "或以下"}时提醒`;
}

/** What to tell the owner about the rule as it stands. Blank fields are caught here first: the server's words for them are vaguer. */
export function verdict(rule: Rule, check: Check | null, problem: string): Say | null {
  const n = clip(rule.needle, 16);
  if (!rule.needle) return { tone: "wait", text: "写几个字，或点下面一行。" };
  if (problem) return { tone: "warn", text: problem };
  if (!check) return null;
  const numeric = isNumeric(rule.kind);
  if (check.count === 0) {
    if (rule.kind !== "appears") return { tone: "warn", text: `没找到含「${n}」的行。换几个字，或点下面一行。` };
    return check.result ? { tone: "ok", text: "现在还没有这样的行。出现时提醒你。" } : { tone: "warn", text: check.error };
  }
  if (check.count > 1 && rule.kind !== "appears") return { tone: "warn", text: `有 ${check.count} 行都含「${n}」。再多写几个字，只对上一行就好。` };
  if (numeric && check.numbers.length === 0) return { tone: "warn", text: `这一行在「${n}」右边没有数字。换一行，或改成「有变化」。` };
  if (numeric && !rule.threshold) return { tone: "wait", text: "填一个数，到了就提醒你。" };
  if (numeric && !isNum(rule.threshold)) return { tone: "warn", text: "只写数字，比如 32 或 -1.5，不带单位。" };
  if (check.error || !check.result) return { tone: "warn", text: check.error || "这一行对不上，换一行试试。" };
  if (check.result.state === "match") {
    return {
      tone: "ok",
      text: rule.kind === "appears" ? "现在已经有了。先记作起点，等它消失再出现才提醒。" : "现在已经符合。先记作起点，等它回落再越过才提醒。",
    };
  }
  return { tone: "ok", text: "对上了。现在还不用提醒。" };
}

export function canStart(rule: Rule, check: Check | null): boolean {
  if (!check || check.error || !check.result) return false;
  if (rule.kind !== "appears" && check.count !== 1) return false;
  return !isNumeric(rule.kind) || isNum(rule.threshold);
}

/** The big reading above the lines: a number, a line, or how many lines are there. */
export function readout(rule: Rule, check: Check | null): { text: string; size: "num" | "word" | "line" } | null {
  if (!check) return null;
  if (rule.kind === "appears") return { size: "word", text: check.count ? `有 ${check.count} 行` : "还没有" };
  if (check.count !== 1) return null;
  if (rule.kind === "change") return { size: "line", text: check.line };
  const value = check.numbers[rule.number];
  return value === undefined ? null : { size: "num", text: value };
}

export function valueText(rule: Rule, r: Reading): string {
  if (rule.kind === "appears") return r.state === "match" ? "出现了" : "还没有";
  if (rule.kind === "change") return r.state === "missing" ? "这一行不见了" : r.line || "（空行）";
  if (r.value !== null) return r.value;
  if (r.state === "missing") return "没找到";
  if (r.state === "ambiguous") return "对不上";
  return "—";
}

export function readingTag(r: Reading): { text: string; tone: "alert" | "base" | "warn" | "quiet" } {
  if (r.alert) return { text: "提醒了", tone: "alert" };
  if (r.edition === 1) return { text: "起点", tone: "base" };
  if (r.state === "ambiguous" || r.state === "different") return { text: "要核对", tone: "warn" };
  return { text: "静默记下", tone: "quiet" };
}

function problemNote(r: Reading, kind: Kind): string {
  if (r.state === "missing") return kind === "appears" ? "" : "这次没找到这一行。打开原处核对一下。";
  if (r.state === "ambiguous") return "这次有好几行都对得上。打开原处核对一下。";
  if (r.state === "different") return "这一行的格式或单位变了，先不比了。打开原处核对一下。";
  return "";
}

function numOf(r: Reading): number | null {
  const v = r.value === null ? NaN : Number.parseFloat(r.value.replace(/,/g, ""));
  return Number.isFinite(v) ? v : null;
}

function isWatch(t: Task): t is Watched {
  return "observer" in t;
}

/** Watch one literal line of a source, without a model. */
export function WatchPage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const { list } = useTasks(store);
  const watches = list.filter(isWatch);
  const watching = watches.filter((t) => !t.archived);
  // Task pages do not show readings, so a put-away watch keeps its record here.
  const kept = watches.filter((t) => t.archived);
  return (
    <Page store={store} label="盯一行" onMenu={onMenu}>
      <div className="watch">
        <header className="watch-head">
          <h1>盯一行</h1>
        </header>
        {(watching.length > 0 || kept.length > 0) && <Watching tasks={watching} kept={kept} go={go} />}
        <NewWatch store={store} go={go} />
      </div>
    </Page>
  );
}

function NewWatch({ store, go }: { store: Store; go: Go }) {
  const [got, setGot] = useState<Got | null>(null);
  const [reading, setReading] = useState(false);
  const [problem, setProblem] = useState("");
  const [needle, setNeedle] = useState("");
  const [kind, setKind] = useState<Kind>("change");
  const [number, setNumber] = useState(0);
  const [threshold, setThreshold] = useState("");
  const [title, setTitle] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [refused, setRefused] = useState("");
  const now = useClock();

  const numeric = isNumeric(kind);
  const rule: Rule = { needle: needle.trim(), kind, number: numeric ? number : 0, threshold: numeric ? threshold.trim() : "" };
  const preview = usePreview(store, got?.sample.stamp ?? "", rule);
  const lines = useMemo(() => (got ? linesOf(got.sample.text) : []), [got]);

  /** `needle` is set for a new source and left alone when the same one is read again. */
  const read = async (source: WatchSource, preset?: string, pasted = false) => {
    setReading(true);
    setProblem("");
    try {
      const sample = await store.call<Sample>("POST", "/samples", { source });
      setGot({ source, sample, readAt: Date.now() / 1000, pasted });
      if (preset !== undefined) {
        setNeedle(preset);
        setNumber(0);
        setTitle(null);
      }
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setReading(false);
    }
  };

  const suggestion = suggestTitle(rule);
  const name = (title ?? suggestion).trim();
  const stale = got !== null && now - got.readAt > STALE;
  const checked = canStart(rule, preview.fresh?.check ?? null);
  const ready = checked && name.length >= 1 && name.length <= 60 && !stale && !starting;

  const start = async () => {
    if (!got || !ready) return;
    setStarting(true);
    setRefused("");
    try {
      // POST /pages makes a watch from the rule and the stamp of the sample it was tried on.
      const id = await store.tasks.create({ goal: name, sources: [got.source], watch: true, rule, stamp: got.sample.stamp });
      go({ page: "task", id });
    } catch (error) {
      setRefused(explain(error));
      setStarting(false);
    }
  };

  return (
    <>
      <section className="watch-step" aria-labelledby="watch-where">
        <h2 id="watch-where">
          <span className="watch-num">1</span>盯哪里
        </h2>
        {got ? (
          <Chosen got={got} lines={lines.length} stale={stale} busy={reading} onAgain={() => void read(got.source, undefined, got.pasted)} onClear={() => setGot(null)} />
        ) : (
          <Pick store={store} go={go} busy={reading} onPick={(source, preset, pasted) => void read(source, preset, pasted)} />
        )}
        {reading && (
          <p className="sub" role="status">
            正在读…
          </p>
        )}
        {problem && (
          <p className="card-state bad" role="alert">
            {problem}
          </p>
        )}
      </section>
      {got && (
        <section className="watch-step" aria-labelledby="watch-line">
          <h2 id="watch-line">
            <span className="watch-num">2</span>盯哪一行
          </h2>
          <Sentence
            needle={needle}
            kind={kind}
            threshold={threshold}
            onNeedle={(v) => {
              setNeedle(v);
              setNumber(0);
            }}
            onKind={setKind}
            onThreshold={setThreshold}
          />
          <Numbers rule={rule} check={preview.shown?.check ?? null} onPick={setNumber} />
          <Now rule={rule} check={preview.shown?.check ?? null} waiting={preview.waiting} say={verdict(rule, preview.shown?.check ?? null, preview.shown?.problem ?? "")} />
          <Lines
            lines={lines}
            needle={rule.needle}
            onPick={(line) => {
              setNeedle(pickNeedle(line, lines));
              setNumber(0);
              setTitle(null);
            }}
          />
        </section>
      )}
      {got && (
        <section className="watch-step" aria-labelledby="watch-name">
          <h2 id="watch-name">
            <span className="watch-num">3</span>
            <label htmlFor="watch-title">叫它</label>
          </h2>
          <input id="watch-title" className="watch-input watch-title" value={title ?? suggestion} maxLength={60} placeholder={suggestion} onChange={(e) => setTitle(e.target.value)} />
          {!name && <p className="watch-say tone-warn">起个名字，60 字以内。</p>}
          <ul className="watch-facts">
            <li>只按字比对这一行，不交给模型，不算用量。</li>
            <li>网页大约 10 分钟看一次，新加坡天气 3 分钟，记录 5 分钟，文件一有新版本就看。不是实时，关掉这个页面也照常。</li>
            <li>现在读到的记作起点。之后读数变了才记一条，只留这一行，别的原文不留。</li>
            <li>到了你定的条件才提醒。这一行不见了、对上好几行、格式变了，也会提醒你去核对。</li>
            <li>提醒时这件任务标成有更新。开着 Mac 客户端会弹一条通知，只写「有一件任务更新了」，不写内容。</li>
          </ul>
          <div className="watch-go">
            <button type="button" className="btn btn-primary" disabled={!ready} onClick={() => void start()}>
              {starting ? "正在开始…" : "开始盯"}
            </button>
            <span className="sub">{stale ? "原文读了有一阵，先点上面的「重读」。" : preview.waiting ? "正在核对这一行…" : !checked ? "对上唯一一行后才能开始。" : ""}</span>
          </div>
          {refused && (
            <p className="card-state bad" role="alert">
              {refused}
            </p>
          )}
        </section>
      )}
    </>
  );
}

function useClock(): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  return now;
}

interface Answer {
  key: string;
  stamp: string;
  check: Check | null;
  problem: string;
}

/** Tries the rule on the sample a moment after the owner stops typing. */
function usePreview(store: Store, stamp: string, rule: Rule): { fresh: Answer | null; shown: Answer | null; waiting: boolean } {
  const key = stamp && rule.needle ? JSON.stringify([stamp, rule]) : "";
  const [answer, setAnswer] = useState<Answer | null>(null);
  useEffect(() => {
    if (!key) return;
    const [s, r] = JSON.parse(key) as [string, Rule];
    let live = true;
    const timer = window.setTimeout(() => {
      store.call<Check>("POST", "/samples/check", { stamp: s, rule: r }).then(
        (check) => {
          if (live) setAnswer({ key, stamp: s, check, problem: "" });
        },
        (error: unknown) => {
          if (live) setAnswer({ key, stamp: s, check: null, problem: explain(error) });
        },
      );
    }, 300);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [store, key]);
  const fresh = answer?.key === key ? answer : null;
  // Until the next answer comes, the last one for the same sample stays up, so the reading does not blink.
  const shown = fresh ?? (key && answer?.stamp === stamp ? answer : null);
  return { fresh, shown, waiting: key !== "" && !fresh };
}

function Pick({ store, go, busy, onPick }: { store: Store; go: Go; busy: boolean; onPick: (source: WatchSource, preset: string, pasted?: boolean) => void }) {
  const [open, setOpen] = useState<"files" | "records" | null>(null);
  const [files, setFiles] = useState<StoredFile[] | null>(null);
  const [records, setRecords] = useState<Space[] | null>(null);
  const [problem, setProblem] = useState("");

  const added = async ([first]: Attached[]) => {
    if (!first) return;
    if (first.source.type !== "text") return onPick(first.source, "");
    // Pasted text never changes, so the server will not watch it as text. As a file it can still be tried.
    setProblem("");
    try {
      const { ref } = await store.tasks.upload("贴的文字.txt", await base64(new Blob([first.source.text])));
      onPick({ type: "file", ref }, "", true);
    } catch (error) {
      setProblem(explain(error));
    }
  };
  const toggle = (pane: "files" | "records") => {
    setOpen(open === pane ? null : pane);
    // Another screen's list: if it cannot be read, there is simply nothing to pick from here.
    if (pane === "files" && files === null) {
      store.call<{ files: StoredFile[] }>("GET", "/files").then(
        (r) => setFiles(r.files),
        () => setFiles([]),
      );
    }
    if (pane === "records" && records === null) {
      store.call<{ instances: Space[] }>("GET", "/spaces").then(
        (r) => setRecords(r.instances),
        () => setRecords([]),
      );
    }
  };

  return (
    <div className="watch-pick">
      <button type="button" className="watch-try" disabled={busy} onClick={() => onPick({ type: "url", url: NEA_URL }, "Changi")}>
        <Icon name="sun" size={24} />
        <span className="watch-try-text">
          <strong>试试新加坡现在的气温</strong>
        </span>
        <Icon name="chevron" />
      </button>
      <p className="sub">或者选自己的：</p>
      <Attach store={store} disabled={busy} onAdd={(items) => void added(items)} />
      <div className="attach-row">
        <button type="button" className="btn btn-soft" aria-expanded={open === "files"} disabled={busy} onClick={() => toggle("files")}>
          <Icon name="copy" /> 交过的文件
        </button>
        <button type="button" className="btn btn-soft" aria-expanded={open === "records"} disabled={busy} onClick={() => toggle("records")}>
          <Icon name="pencil" /> 我的记录
        </button>
      </div>
      {open === "files" && (
        <Choices
          items={files?.map((f) => ({ key: f.ref, name: f.name, note: `${formatTime(f.updated_at)} 交来` })) ?? null}
          busy={busy}
          onChoose={(ref) => onPick({ type: "file", ref }, "")}
          empty={<p className="sub">还没有交过文件。用上面的「文件」交一份。</p>}
        />
      )}
      {open === "records" && (
        <Choices
          items={records?.map((r) => ({ key: r.id, name: r.title, note: `${formatTime(r.updated)} 改过` })) ?? null}
          busy={busy}
          onChoose={(id) => onPick({ type: "space", instance: id, name: records?.find((r) => r.id === id)?.title ?? "" }, "")}
          empty={
            <p className="sub">
              还没有记录。
              <button type="button" className="link-btn" onClick={() => go({ page: "records" })}>
                去「我的记录」记一笔
              </button>
            </p>
          }
        />
      )}
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
    </div>
  );
}

function Choices({ items, busy, onChoose, empty }: { items: { key: string; name: string; note: string }[] | null; busy: boolean; onChoose: (key: string) => void; empty: ReactNode }) {
  if (items === null) return <p className="sub">正在读…</p>;
  if (items.length === 0) return empty;
  return (
    <ul className="plain watch-choices">
      {items.map((item) => (
        <li key={item.key}>
          <button type="button" disabled={busy} onClick={() => onChoose(item.key)}>
            <strong>{item.name}</strong>
            <span className="sub">{item.note}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}

function Chosen({ got, lines, stale, busy, onAgain, onClear }: { got: Got; lines: number; stale: boolean; busy: boolean; onAgain: () => void; onClear: () => void }) {
  const { source, sample } = got;
  const name = sample.name || (source.type === "url" ? source.url : source.type === "space" ? source.name : "文件");
  return (
    <>
      <div className="watch-chosen">
        <div className="watch-chosen-main">
          <strong title={source.type === "url" ? source.url : name}>{name}</strong>
          <span className={stale ? "sub watch-stale" : "sub"}>
            {formatTime(sample.at)} 读到 {lines} 行{sample.truncated ? "。太长了，只读了前面一段" : ""}
            {stale ? "。读了有一阵，重读一次再开始" : ""}
          </span>
        </div>
        <button type="button" className="btn btn-quiet" disabled={busy} onClick={onAgain}>
          <Icon name="refresh" /> 重读
        </button>
        <button type="button" className="btn btn-quiet" disabled={busy} onClick={onClear}>
          换一个
        </button>
      </div>
      {got.pasted ? (
        <p className="sub">贴的文字存成了一份文件，它不会自己变。适合先试试规则。</p>
      ) : (
        source.type === "file" && !inApp && <p className="sub">网页上传的文件不会自己更新。在 Mac 客户端里选的文件，原文件改了会送来新版本。</p>
      )}
      {source.type === "url" && source.url === NEA_URL && <NeaCredit />}
    </>
  );
}

/** The licence asks for this wherever the readings are shown. */
function NeaCredit() {
  return (
    <p className="sub">
      数据来自新加坡环境局 NEA 的公开记录 ·{" "}
      <a href={LICENCE_URL} target="_blank" rel="noreferrer noopener">
        data.gov.sg 开放数据许可
      </a>
    </p>
  );
}

function Sentence({
  needle,
  kind,
  threshold,
  onNeedle,
  onKind,
  onThreshold,
}: {
  needle: string;
  kind: Kind;
  threshold: string;
  onNeedle: (v: string) => void;
  onKind: (k: Kind) => void;
  onThreshold: (v: string) => void;
}) {
  return (
    <>
      <div className="watch-sentence">
        <label htmlFor="watch-needle">含</label>
        <input id="watch-needle" className="watch-input watch-needle" value={needle} maxLength={80} placeholder="比如 Changi" autoComplete="off" spellCheck={false} onChange={(e) => onNeedle(e.target.value)} />
        <span>的那一行</span>
      </div>
      <div className="watch-sentence">
        <span id="watch-when">等它</span>
        <div className="seg" role="group" aria-labelledby="watch-when">
          {KINDS.map((k) => (
            <button key={k.kind} type="button" aria-pressed={kind === k.kind} onClick={() => onKind(k.kind)}>
              {k.label}
            </button>
          ))}
        </div>
        {isNumeric(kind) && (
          <>
            <input className="watch-input watch-threshold" value={threshold} inputMode="decimal" placeholder="32" autoComplete="off" aria-label={kind === "gte" ? "涨到多少" : "降到多少"} onChange={(e) => onThreshold(e.target.value)} />
            <span>{kind === "gte" ? "或以上" : "或以下"}</span>
          </>
        )}
        <span>就提醒我</span>
      </div>
    </>
  );
}

function Numbers({ rule, check, onPick }: { rule: Rule; check: Check | null; onPick: (i: number) => void }) {
  if (!isNumeric(rule.kind) || !check || check.count !== 1 || check.numbers.length < 2) return null;
  return (
    <div className="watch-numbers">
      <span className="sub" id="watch-numbers">
        这一行右边有 {check.numbers.length} 个数，盯哪个
      </span>
      <div className="watch-number-row" role="group" aria-labelledby="watch-numbers">
        {check.numbers.map((v, i) => (
          <button key={`${i}-${v}`} type="button" aria-pressed={i === rule.number} onClick={() => onPick(i)}>
            {v}
          </button>
        ))}
      </div>
    </div>
  );
}

function Now({ rule, check, waiting, say }: { rule: Rule; check: Check | null; waiting: boolean; say: Say | null }) {
  const big = readout(rule, check);
  return (
    <div className={`watch-now${waiting ? " waiting" : ""}`} aria-live="polite">
      <span className="sub">{waiting ? "在对…" : "现在读到"}</span>
      <div className="watch-now-value">{big ? <span className={`watch-big-${big.size}`}>{big.text}</span> : <span className="watch-big-none">—</span>}</div>
      {say && <p className={`watch-say tone-${say.tone}`}>{say.text}</p>}
    </div>
  );
}

function Lines({ lines, needle, onPick }: { lines: string[]; needle: string; onPick: (line: string) => void }) {
  const hits = needle ? lines.filter((l) => l.includes(needle)) : lines;
  const shown = hits.slice(0, 40);
  return (
    <div className="watch-lines">
      <p className="watch-lines-head">
        <span>{needle ? `原文里含「${clip(needle, 12)}」的 ${hits.length} 行` : `原文 ${lines.length} 行`}</span>
        <span>点一行就盯它</span>
      </p>
      {shown.length > 0 ? (
        <ol className="plain watch-line-list">
          {shown.map((line, i) => (
            <li key={`${i}-${line.slice(0, 20)}`}>
              <button type="button" onClick={() => onPick(line)}>
                <Marked text={clip(line, 160)} needle={needle} />
              </button>
            </li>
          ))}
        </ol>
      ) : (
        <p className="sub">没有含这几个字的行。</p>
      )}
      {hits.length > shown.length && <p className="sub">还有 {hits.length - shown.length} 行。写得具体些就能找到。</p>}
    </div>
  );
}

function Marked({ text, needle }: { text: string; needle: string }) {
  const i = needle ? text.indexOf(needle) : -1;
  if (i < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, i)}
      <mark>{needle}</mark>
      {text.slice(i + needle.length)}
    </>
  );
}

function Watching({ tasks, kept, go }: { tasks: Watched[]; kept: Watched[]; go: Go }) {
  return (
    <section className="watch-step" aria-labelledby="watch-list-h">
      <h2 id="watch-list-h">在盯的</h2>
      {tasks.length === 0 && <p className="sub">现在没有在盯的。</p>}
      <ul className="plain watch-list">
        {tasks.map((t) => (
          <WatchedItem key={t.id} task={t} go={go} />
        ))}
      </ul>
      {kept.length > 0 && (
        <details className="watch-history">
          <summary>收起来的 {kept.length} 个，记录都在</summary>
          <ul className="plain watch-list">
            {kept.map((t) => (
              <WatchedItem key={t.id} task={t} go={go} />
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

function WatchedItem({ task, go }: { task: Watched; go: Go }) {
  const { rule, readings } = task.observer;
  const latest = readings[0];
  const source = task.sources[0];
  const link = source?.url?.startsWith("https://") ? source.url : "";
  const note = latest ? problemNote(latest, rule.kind) : "";
  const status =
    task.status === "error"
      ? task.error
      : task.archived
        ? "收起来了，不再看"
        : !task.watch
          ? "暂停了"
          : [task.checked !== null ? `${formatTime(task.checked)} 看过` : "还没看过", task.due ? `下次约 ${formatTime(task.due)}` : ""].filter(Boolean).join(" · ");
  return (
    <li className="watch-item">
      <button type="button" className="watch-item-head" onClick={() => go({ page: "task", id: task.id })}>
        <strong>{task.title || task.goal}</strong>
        <span className="sub">{ruleSentence(rule)}</span>
      </button>
      {latest && <ReadingLine rule={rule} r={latest} prev={readings[1]} hero />}
      {note && <p className="watch-say tone-warn">{note}</p>}
      <p className={task.status === "error" ? "sub tone-bad" : "sub"}>{status}</p>
      {source && (
        <p className="sub">
          盯的是 {link ? (
            <a href={link} target="_blank" rel="noreferrer noopener">
              {source.name || link}
            </a>
          ) : (
            source.name
          )}
        </p>
      )}
      {link === NEA_URL && <NeaCredit />}
      {readings.length > 1 && (
        <details className="watch-history">
          <summary>记下的 {readings.length} 次</summary>
          {isNumeric(rule.kind) && <Spark readings={readings} threshold={rule.threshold} />}
          <ol className="plain">
            {readings.map((r, i) => (
              <li key={`${r.at}-${i}`}>
                <ReadingLine rule={rule} r={r} prev={readings[i + 1]} />
              </li>
            ))}
          </ol>
          <button type="button" className="btn btn-soft" onClick={() => carry(task, go)}>
            带进新任务
          </button>
        </details>
      )}
    </li>
  );
}

/** The readings, oldest first, become text for a task: DQX reads them, the source is not fetched again. */
function carry(task: Watched, go: Go): void {
  const { rule, readings } = task.observer;
  const name = task.title || task.goal;
  const text = [ruleSentence(rule), ...[...readings].reverse().map((r) => `${formatTime(r.at)}  ${valueText(rule, r)}`)].join("\n");
  carryToNewTask(go, `看看「${name}」这段时间的变化，说说要不要做点什么`, `盯一行 · ${name} 的读数`, text);
}

function ReadingLine({ rule, r, prev, hero = false }: { rule: Rule; r: Reading; prev: Reading | undefined; hero?: boolean }) {
  const tag = readingTag(r);
  const v = numOf(r);
  const p = prev ? numOf(prev) : null;
  const delta = isNumeric(rule.kind) && v !== null && p !== null && v !== p ? v - p : null;
  return (
    <p className={`watch-reading${hero ? " hero" : ""}`}>
      <time>{formatTime(r.at)}</time>
      <span className={rule.kind === "change" ? "watch-reading-line" : "watch-reading-value"}>{clip(valueText(rule, r), hero ? 220 : 140)}</span>
      {delta !== null && <span className="watch-delta">{delta > 0 ? `+${round(delta)}` : `−${round(-delta)}`}</span>}
      <span className={`watch-tag ${tag.tone}`}>{tag.text}</span>
    </p>
  );
}

function round(d: number): string {
  return String(d < 1 ? Math.round(d * 100) / 100 : Math.round(d * 10) / 10);
}

/** Recent numeric readings, oldest on the left, with the threshold as a dashed line. */
function Spark({ readings, threshold }: { readings: Reading[]; threshold: string }) {
  const points = readings
    .map((r) => ({ v: numOf(r), alert: r.alert }))
    .filter((p): p is { v: number; alert: boolean } => p.v !== null)
    .reverse();
  if (points.length < 2) return null;
  const limit = Number.parseFloat(threshold);
  const values = [...points.map((p) => p.v), ...(Number.isFinite(limit) ? [limit] : [])];
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const span = hi - lo || 1;
  const [W, H, P] = [320, 80, 8];
  const x = (i: number) => P + ((W - 2 * P) * i) / (points.length - 1);
  const y = (v: number) => P + (H - 2 * P) * (1 - (v - lo) / span);
  const path = points.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(p.v).toFixed(1)}`).join(" ");
  const first = points[0]?.v;
  const last = points[points.length - 1]?.v;
  return (
    <svg className="watch-spark" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`最近 ${points.length} 个读数，从 ${first} 到 ${last}`}>
      {Number.isFinite(limit) && <path className="watch-spark-limit" d={`M${P} ${y(limit).toFixed(1)} H${W - P}`} />}
      <path className="watch-spark-line" d={path} />
      {points.map((p, i) => (
        <circle key={i} className={p.alert ? "watch-spark-alert" : "watch-spark-dot"} cx={x(i)} cy={y(p.v)} r={p.alert ? 4 : 2.2} />
      ))}
    </svg>
  );
}
