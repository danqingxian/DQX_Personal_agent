import { useEffect, useState } from "react";
import type { ChangeEvent, ReactNode } from "react";
import { Rejected } from "../api/errors";
import type { Task } from "../api/pages";
import { Icon } from "../components/Icon";
import { base64 } from "../host";
import { formatTime } from "../state/describe";
import { useTasks, type Store } from "../state/store";
import { Page } from "./Page";
import type { Go } from "./Shell";
import "../styles/engineering.css";
import { carryToNewTask } from "./Tasks";

// Shapes of /api/jobs (docs/CONTRACT.md, dqx/app/pages/jobs.py). Times are UNIX seconds.
export type Runner = "codex" | "dsh";
export type Check = "python" | "node" | "none";
export type JobState = "review" | "running" | "stopped" | "failed" | "ready" | "accepted" | "rejected";
export type Verdict = "pass" | "fail" | "none";
export interface Version {
  n: number;
  at: number;
  runner: Runner;
  summary: string;
  note?: string;
  verdict: Verdict;
  test: string;
  changes: { path: string; kind: "added" | "changed" | "removed"; diff: string }[];
  accepted: boolean;
}
export interface Job {
  id: string;
  name: string;
  runner: Runner;
  goal: string;
  check: Check;
  /** The linked task's id, or "". */
  project: string;
  state: JobState;
  verdict?: Verdict;
  omitted: number;
  count: number;
  revision: number;
  updated: number;
  error: string;
}
export interface Detail extends Job {
  files: string[];
  steps: { at: number; text: string }[];
  versions: Version[];
}
export interface Catalog {
  runners: { id: Runner; name: string; available: boolean; hint: string }[];
  jobs: Job[];
}

type Props = { store: Store; id: string | undefined; go: Go; onMenu: () => void };

const EXAMPLE_NAME = "时钟加分钟";
const EXAMPLE_GOAL = "修好 19:15 加 45 和 65 分钟算不出 21:05 的问题，也要处理跨天。读测试，先复现再改代码，跑通所有测试。";
const MIB = 1024 * 1024;
// The server's limits (dqx/app/pages/checkout.py), checked here so a refusal comes before the upload.
const LIMIT = 6 * MIB;
const MAX_FILES = 1200;

const RUNNERS: Runner[] = ["codex", "dsh"];
const RUNNER_NAME: Record<Runner, string> = { codex: "Codex", dsh: "DeepSeek Harness" };
const CHECKS: { id: Check; name: string; line: string }[] = [
  { id: "python", name: "Python 测试", line: "python3 -m unittest discover" },
  { id: "node", name: "Node 测试", line: "node --test" },
  { id: "none", name: "不跑测试", line: "改完由你自己看" },
];
const STATE_NAME: Record<JobState, string> = {
  review: "等你授权",
  running: "正在做",
  stopped: "已停下",
  failed: "没做完",
  ready: "待核对",
  accepted: "已采用",
  rejected: "没采用",
};
type Tone = "wait" | "busy" | "done" | "bad" | "";
const STATE_TONE: Record<JobState, Tone> = { review: "wait", running: "busy", stopped: "", failed: "bad", ready: "wait", accepted: "done", rejected: "" };
const VERDICT: Record<Verdict, string> = { pass: "测试通过", fail: "测试没过", none: "没跑测试" };
const VERDICT_TONE: Record<Verdict, Tone> = { pass: "done", fail: "bad", none: "" };
const KIND: Record<Version["changes"][number]["kind"], string> = { added: "新增", changed: "修改", removed: "删除" };

// Mirrors checkout.py: these folders are left out, these files make the server refuse the whole project.
const SKIP = new Set([".git", ".hg", ".svn", ".venv", ".cache", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "__macosx", ".ds_store", "node_modules", ".idea", ".vscode", ".codex", ".dsh", ".claude", ".cursor", "dist", "build", "target", "coverage", ".next", ".turbo"]);
const PRIVATE = new Set([".npmrc", ".pypirc", ".netrc", ".ssh", ".aws", "credentials.json", "auth.json", "id_rsa", "id_ed25519", "secrets.json", ".gitconfig", ".git-credentials", ".envrc"]);

const enc = encodeURIComponent;
const runnerName = (r: Runner, cat: Catalog | null) => cat?.runners.find((x) => x.id === r)?.name || RUNNER_NAME[r];

function say(error: unknown): string {
  if (error instanceof Rejected) return error.error.message;
  return "没连上服务器，再试一次。";
}

/* ---- pure parts, tested in Engineering.test.ts ---------------------------- */

/** What a status reads as on a job. A returned version whose tests failed is not "待核对" but a failure. */
export function pillOf(state: JobState, verdict: Verdict | undefined): { text: string; tone: Tone } {
  if (state === "ready" && verdict === "fail") return { text: "测试没过", tone: "bad" };
  return { text: STATE_NAME[state], tone: STATE_TONE[state] };
}

/** Whether the server keeps a path, leaves it out, or refuses the project because of it. */
export function classify(path: string): "keep" | "skip" | "private" {
  const names = path.split("/").map((p) => p.toLowerCase());
  if (names.some((n) => SKIP.has(n))) return "skip";
  if (names.some((n) => PRIVATE.has(n) || n.startsWith(".env") || /\.(key|pem|p12|pfx)$/.test(n))) return "private";
  return "keep";
}

/** Splits a project's files into those to send, a count of those left out, and a few that must go first. */
export function sortOut<T>(items: T[], path: (item: T) => string): { keep: T[]; skipped: number; flagged: string[] } {
  const keep: T[] = [];
  const flagged: string[] = [];
  let skipped = 0;
  for (const item of items) {
    const kind = classify(path(item));
    if (kind === "skip") skipped++;
    else keep.push(item);
    if (kind === "private" && flagged.length < 4) flagged.push(path(item));
  }
  return { keep, skipped, flagged };
}

export function limitProblems(count: number, bytes: number, flagged: string[]): string[] {
  const problems: string[] = [];
  if (bytes >= LIMIT) problems.push(`打包后有 ${(bytes / MIB).toFixed(1)} MiB，需要小于 6 MiB。`);
  if (count > MAX_FILES) problems.push(`里面有 ${count} 个文件，最多 ${MAX_FILES} 个。`);
  if (count === 0) problems.push("里面没有能交的文件。");
  if (flagged.length) problems.push(`里面有不该带的内容，比如 ${flagged.join("、")}。请去掉后再选。`);
  return problems;
}

/** Reads only a zip's directory: the names of its files, or null if it has none to read. */
export function inspectZip(buf: ArrayBuffer): string[] | null {
  const v = new DataView(buf);
  const len = buf.byteLength;
  const text = new TextDecoder();
  for (let i = len - 22; i >= Math.max(0, len - 65557); i--) {
    if (v.getUint32(i, true) !== 0x06054b50) continue;
    const total = v.getUint16(i + 10, true);
    let p = v.getUint32(i + 16, true);
    const names: string[] = [];
    for (let k = 0; k < total && p + 46 <= len; k++) {
      if (v.getUint32(p, true) !== 0x02014b50) break;
      const n = v.getUint16(p + 28, true);
      const name = text.decode(new Uint8Array(buf, p + 46, Math.min(n, len - p - 46)));
      if (!name.endsWith("/")) names.push(name);
      p += 46 + n + v.getUint16(p + 30, true) + v.getUint16(p + 32, true);
    }
    return names;
  }
  return null;
}

const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});

export function crc32(bytes: Uint8Array): number {
  let c = 0xffffffff;
  for (const b of bytes) c = CRC_TABLE[(c ^ b) & 0xff]! ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

/**
 * A zip of the given files, stored without compression. Flag bit 11 says the
 * names are UTF-8, so the server reads Chinese file names as written.
 */
export function zipFiles(files: { name: string; data: Uint8Array }[]): Uint8Array<ArrayBuffer> {
  const entries = files.map((f) => ({ name: new TextEncoder().encode(f.name), data: f.data, crc: crc32(f.data) }));
  const local = entries.reduce((s, e) => s + 30 + e.name.length + e.data.length, 0);
  const central = entries.reduce((s, e) => s + 46 + e.name.length, 0);
  const out = new Uint8Array(local + central + 22);
  const v = new DataView(out.buffer);
  // The fields a local header and its central entry share, in the same order.
  const shared = (at: number, e: (typeof entries)[number]) => {
    v.setUint16(at, 20, true);
    v.setUint16(at + 2, 0x0800, true);
    v.setUint16(at + 8, 0x21, true); // 1980-01-01; the date is not used
    v.setUint32(at + 10, e.crc, true);
    v.setUint32(at + 14, e.data.length, true);
    v.setUint32(at + 18, e.data.length, true);
    v.setUint16(at + 22, e.name.length, true);
  };
  const offsets: number[] = [];
  let p = 0;
  for (const e of entries) {
    offsets.push(p);
    v.setUint32(p, 0x04034b50, true);
    shared(p + 4, e);
    out.set(e.name, p + 30);
    out.set(e.data, p + 30 + e.name.length);
    p += 30 + e.name.length + e.data.length;
  }
  entries.forEach((e, i) => {
    v.setUint32(p, 0x02014b50, true);
    v.setUint16(p + 4, 20, true);
    shared(p + 6, e);
    v.setUint32(p + 42, offsets[i]!, true);
    out.set(e.name, p + 46);
    p += 46 + e.name.length;
  });
  v.setUint32(p, 0x06054b50, true);
  v.setUint16(p + 8, entries.length, true);
  v.setUint16(p + 10, entries.length, true);
  v.setUint32(p + 12, central, true);
  v.setUint32(p + 16, local, true);
  return out;
}

/* ---- the screen ----------------------------------------------------------- */

/** Hand a copy of a project to Codex or DeepSeek Harness, check each version, take one. */
export function EngineeringPage({ store, id, go, onMenu }: Props) {
  if (id === "new") return <NewJob store={store} go={go} onMenu={onMenu} />;
  if (id) return <JobView store={store} id={id} go={go} onMenu={onMenu} />;
  return <JobList store={store} go={go} onMenu={onMenu} />;
}

/** Which engineers the machine DQX runs on has, and the jobs handed over so far. */
function useCatalog(store: Store) {
  const [cat, setCat] = useState<Catalog | null>(null);
  const [error, setError] = useState("");
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let off = false;
    store.call<Catalog>("GET", "/jobs").then(
      (c) => {
        if (off) return;
        setCat(c);
        setError("");
      },
      (e: unknown) => {
        if (!off) setError(say(e));
      },
    );
    return () => {
      off = true;
    };
  }, [store, tick]);
  return { cat, error, recheck: () => setTick((n) => n + 1) };
}

function Pill({ state, verdict }: { state: JobState; verdict?: Verdict | undefined }) {
  const { text, tone } = pillOf(state, verdict);
  return (
    <span className={`eng-pill is-${tone || "plain"}`}>
      {state === "running" && <i className="eng-pulse" aria-hidden="true" />}
      {text}
    </span>
  );
}

function Problem({ children }: { children: ReactNode }) {
  return (
    <p className="notice warn" role="alert">
      {children}
    </p>
  );
}

function Back({ go }: { go: Go }) {
  return (
    <button className="link-btn eng-back" onClick={() => go({ page: "jobs" })}>
      交给工程师
    </button>
  );
}

/* ---- the list --------------------------------------------------------------- */

function JobList({ store, go, onMenu }: Omit<Props, "id">) {
  const { cat, error, recheck } = useCatalog(store);
  const jobs = [...(cat?.jobs ?? [])].sort((a, b) => b.updated - a.updated);
  const none = cat !== null && !cat.runners.some((r) => r.available);
  return (
    <Page store={store} label="交给工程师" onMenu={onMenu}>
      <div className="section-head">
        <h1>交给工程师</h1>
        <button className="btn btn-primary" onClick={() => go({ page: "jobs", id: "new" })}>
          <Icon name="plus" /> 交一件事
        </button>
      </div>

      <section>
        <h2>工程师</h2>
        {error && <Problem>{error}</Problem>}
        {none && <p className="eng-note">工程师在装了 Codex 或 DeepSeek Harness 的 Mac 上干活，DQX 所在的这台机器上没有，以前交过的还能看。</p>}
        <ul className="plain eng-runners">
          {RUNNERS.map((id) => {
            const info = cat?.runners.find((x) => x.id === id);
            return (
              <li key={id} className="eng-runner">
                <span className={`eng-runner-mark${info?.available ? " on" : ""}`} aria-hidden="true">
                  <Icon name={info?.available ? "check" : "tool"} size={18} />
                </span>
                <span className="eng-runner-main">
                  <strong>{info?.name || RUNNER_NAME[id]}</strong>
                  <span className={info?.available ? "eng-ok" : "sub"}>{!cat ? "正在看…" : info?.hint || (info?.available ? "找到了命令行工具" : "还没找到命令行工具")}</span>
                </span>
              </li>
            );
          })}
        </ul>
        <p className="sub eng-small">
          <button className="link-btn" onClick={recheck}>
            重新检查
          </button>
        </p>
      </section>

      <section>
        <h2>交过的</h2>
        {cat && jobs.length === 0 && <p className="sub">还没有交过。可以先用练习题试一次。</p>}
        <ul className="plain eng-list">
          {jobs.map((j) => (
            <li key={j.id}>
              <button onClick={() => go({ page: "jobs", id: j.id })}>
                <span className="eng-list-main">
                  <strong>{j.name}</strong>
                  <span className="sub">{j.goal}</span>
                </span>
                <span className="eng-list-side">
                  <Pill state={j.state} verdict={j.verdict} />
                  <span className="sub">
                    {runnerName(j.runner, cat)} · {formatTime(j.updated)}
                  </span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      </section>
    </Page>
  );
}

/* ---- handing a job over ------------------------------------------------------ */

/** A project picked from disk, already checked against the server's limits. */
interface Pack {
  label: string;
  zip: Blob | null;
  size: number;
  count: number;
  skipped: number;
  problems: string[];
}

async function packZip(file: File): Promise<Pack> {
  const pack: Pack = { label: file.name.replace(/\.zip$/i, ""), zip: null, size: file.size, count: 0, skipped: 0, problems: [] };
  if (!/\.zip$/i.test(file.name)) return { ...pack, problems: ["请选一个 .zip 压缩包。"] };
  if (file.size >= LIMIT) return { ...pack, problems: limitProblems(1, file.size, []) };
  const names = inspectZip(await file.arrayBuffer());
  if (!names) return { ...pack, problems: ["这个压缩包读不出目录，可能已损坏。"] };
  const { keep, skipped, flagged } = sortOut(names, (n) => n);
  const problems = limitProblems(keep.length, file.size, flagged);
  return { ...pack, zip: problems.length ? null : file, count: keep.length, skipped, problems };
}

/** Zips a picked folder here, leaving out what the server would leave out anyway. */
async function packFolder(list: File[]): Promise<Pack> {
  const path = (f: File) => f.webkitRelativePath || f.name;
  const label = path(list[0]!).split("/")[0] ?? "";
  const { keep, skipped, flagged } = sortOut(list, path);
  const bytes = keep.reduce((s, f) => s + f.size, 0);
  const problems = limitProblems(keep.length, bytes, flagged);
  const big = keep.find((f) => f.size > MIB);
  if (big) problems.push(`${path(big)} 超过 1 MiB。只放代码和文档这类纯文本。`);
  const pack: Pack = { label, zip: null, size: bytes, count: keep.length, skipped, problems };
  if (problems.length) return pack;
  const zip = zipFiles(await Promise.all(keep.map(async (f) => ({ name: path(f), data: new Uint8Array(await f.arrayBuffer()) }))));
  const over = limitProblems(keep.length, zip.length, []);
  return { ...pack, size: zip.length, zip: over.length ? null : new Blob([zip], { type: "application/zip" }), problems: over };
}

function NewJob({ store, go, onMenu }: Omit<Props, "id">) {
  const { cat, error: catError, recheck } = useCatalog(store);
  const { list } = useTasks(store);
  const [source, setSource] = useState<"example" | "own">("example");
  const [pack, setPack] = useState<Pack | null>(null);
  const [reading, setReading] = useState(false);
  const [goal, setGoal] = useState(EXAMPLE_GOAL);
  const [name, setName] = useState(EXAMPLE_NAME);
  const [runner, setRunner] = useState<Runner>("codex");
  const [check, setCheck] = useState<Check>("python");
  const [project, setProject] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const tasks = list.filter((t) => !t.archived);

  function choose(next: "example" | "own") {
    setSource(next);
    setError("");
    if (next === "example") {
      setCheck("python");
      if (!goal.trim()) setGoal(EXAMPLE_GOAL);
      if (!name.trim() || name === pack?.label) setName(EXAMPLE_NAME);
    } else {
      if (goal === EXAMPLE_GOAL) setGoal("");
      if (name === EXAMPLE_NAME) setName(pack?.label ?? "");
    }
  }

  async function pick(e: ChangeEvent<HTMLInputElement>, folder: boolean) {
    const files = [...(e.target.files ?? [])];
    e.target.value = "";
    if (!files.length) return;
    setReading(true);
    try {
      const next = folder ? await packFolder(files) : await packZip(files[0]!);
      setPack(next);
      if (!name.trim() || name === EXAMPLE_NAME || name === pack?.label) setName(next.label);
    } catch {
      setPack({ label: files[0]!.name, zip: null, size: 0, count: 0, skipped: 0, problems: ["读不了这些文件，请重新选。"] });
    } finally {
      setReading(false);
    }
  }

  const ready = source === "example" || pack?.zip;
  const missing = !goal.trim() ? "写一句想让它做什么。" : !name.trim() ? "给这件事起个名字。" : !ready ? "先选一份合格的代码。" : "";

  async function submit() {
    if (missing || busy) return;
    setBusy(true);
    setError("");
    try {
      const body = {
        request_id: crypto.randomUUID(),
        name: name.trim(),
        runner,
        goal: goal.trim(),
        check,
        project,
        ...(source === "example" || !pack?.zip ? { example: true } : { zip: await base64(pack.zip) }),
      };
      const made = await store.call<Detail>("POST", "/jobs", body);
      go({ page: "jobs", id: made.id });
    } catch (e) {
      setError(say(e));
      setBusy(false);
    }
  }

  return (
    <Page store={store} label="交一件事" onMenu={onMenu}>
      <div className="eng-narrow">
        <Back go={go} />
        <h1>交一件事</h1>

        <form
          className="eng-form"
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <fieldset className="eng-step">
            <legend>
              <b>1</b>交哪份代码
            </legend>
            <div className="eng-choices">
              <label className={`eng-choice${source === "example" ? " on" : ""}`}>
                <input type="radio" name="eng-src" checked={source === "example"} onChange={() => choose("example")} />
                <span className="eng-badge" aria-hidden="true">
                  19:15
                </span>
                <span>
                  <strong>练习题：时钟加分钟</strong>
                  <span className="sub">一份小的 Python 工程，自带测试。</span>
                </span>
              </label>
              <label className={`eng-choice${source === "own" ? " on" : ""}`}>
                <input type="radio" name="eng-src" checked={source === "own"} onChange={() => choose("own")} />
                <span className="eng-badge" aria-hidden="true">
                  <Icon name="file" size={20} />
                </span>
                <span>
                  <strong>我自己的项目</strong>
                  <span className="sub">选一个文件夹，或一个 ZIP。</span>
                </span>
              </label>
            </div>
            {source === "own" && (
              <div className="eng-drop">
                <div className="eng-drop-btns">
                  <label className="btn btn-soft">
                    <input className="eng-hide" type="file" webkitdirectory="" multiple disabled={reading} onChange={(e) => void pick(e, true)} />
                    选文件夹
                  </label>
                  <label className="btn btn-soft">
                    <input className="eng-hide" type="file" accept=".zip,application/zip" disabled={reading} onChange={(e) => void pick(e, false)} />
                    选 ZIP
                  </label>
                </div>
                {reading && <p className="sub">正在打包…</p>}
                {pack && !reading && (
                  <p className="eng-file">
                    {pack.label} · {(pack.size / 1024).toFixed(0)} KB{pack.count ? ` · ${pack.count} 个文件` : ""}
                    {pack.skipped ? ` · 跳过 ${pack.skipped} 个` : ""}
                  </p>
                )}
                <p className="sub eng-small">只放代码和文档这类纯文本，每个文件不超过 1 MiB。依赖、缓存和 .git 会跳过；带密钥的文件要先去掉。打包后小于 6 MiB，最多 1200 个文件。</p>
                {!reading && pack?.problems.map((p) => <Problem key={p}>{p}</Problem>)}
              </div>
            )}
          </fieldset>

          <fieldset className="eng-step">
            <legend>
              <b>2</b>想让它做什么
            </legend>
            <label className="form-field">
              <span className="eng-sr">目标</span>
              <textarea rows={4} maxLength={4000} value={goal} onChange={(e) => setGoal(e.target.value)} placeholder="比如：登录页在手机上按钮叠在一起了。先找到原因再改，跑通测试。" />
            </label>
            <label className="form-field">
              <span>名字</span>
              <input value={name} maxLength={60} onChange={(e) => setName(e.target.value)} placeholder="一眼能认出这件事" />
            </label>
          </fieldset>

          <fieldset className="eng-step">
            <legend>
              <b>3</b>请谁来做
            </legend>
            <RunnerChoice value={runner} onChange={setRunner} cat={cat} name="eng-runner-new" />
            {catError && <Problem>{catError}</Problem>}
            <p className="sub eng-small">
              <button type="button" className="link-btn" onClick={recheck}>
                重新检查
              </button>
            </p>
          </fieldset>

          <fieldset className="eng-step">
            <legend>
              <b>4</b>怎么算做好
            </legend>
            <div className="eng-checks">
              {CHECKS.map((c) => {
                const locked = source === "example" && c.id !== "python";
                return (
                  <label key={c.id} className={`eng-choice eng-check${check === c.id ? " on" : ""}${locked ? " off" : ""}`}>
                    <input type="radio" name="eng-check" disabled={locked} checked={check === c.id} onChange={() => setCheck(c.id)} />
                    <span>
                      <strong>{c.name}</strong>
                      <code>{c.line}</code>
                    </span>
                  </label>
                );
              })}
            </div>
          </fieldset>

          <fieldset className="eng-step">
            <legend>
              <b>5</b>关联一个任务<span className="eng-opt">可不选</span>
            </legend>
            <label className="form-field">
              <span className="eng-sr">关联任务</span>
              <select value={project} onChange={(e) => setProject(e.target.value)}>
                <option value="">不关联</option>
                {tasks.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.title || t.goal}
                  </option>
                ))}
              </select>
            </label>
          </fieldset>


          {error && <Problem>{error}</Problem>}
          <div className="eng-submit">
            {missing && <span className="sub">{missing}</span>}
            <button className="btn btn-primary" type="submit" disabled={!!missing || busy || reading}>
              {busy ? "正在放进去…" : "放进副本"}
            </button>
          </div>
        </form>
      </div>
    </Page>
  );
}

function RunnerChoice({ value, onChange, cat, name }: { value: Runner; onChange: (r: Runner) => void; cat: Catalog | null; name: string }) {
  return (
    <div className="eng-choices">
      {RUNNERS.map((id) => {
        const info = cat?.runners.find((x) => x.id === id);
        return (
          <label key={id} className={`eng-choice${value === id ? " on" : ""}`}>
            <input type="radio" name={name} checked={value === id} onChange={() => onChange(id)} />
            <span>
              <strong>{info?.name || RUNNER_NAME[id]}</strong>
              <span className={info?.available ? "eng-ok" : "sub"}>{!cat ? "正在看…" : info?.available ? "已找到命令行工具" : info?.hint || "DQX 所在的机器上还没找到"}</span>
            </span>
          </label>
        );
      })}
    </div>
  );
}

/* ---- one job ------------------------------------------------------------------ */

type Ask = { kind: "run" | "again"; runner: Runner; note: string };

function JobView({ store, id, go, onMenu }: Props & { id: string }) {
  const { cat, error: catError, recheck } = useCatalog(store);
  const { list } = useTasks(store);
  const [job, setJob] = useState<Detail | null>(null);
  const [loadError, setLoadError] = useState("");
  // Kept apart from loadError: the read that follows a refusal must not wipe out why it was refused.
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [ask, setAsk] = useState<Ask | null>(null);
  const [nudge, setNudge] = useState(0);
  const running = job?.state === "running";
  const path = `/jobs/${enc(id)}`;

  useEffect(() => {
    let off = false;
    const load = () =>
      store.call<Detail>("GET", path).then(
        (d) => {
          if (off) return;
          setJob(d);
          setLoadError("");
        },
        (e: unknown) => {
          if (!off) setLoadError(say(e));
        },
      );
    void load();
    // Steps arrive while it works; nothing else changes the job on its own.
    const timer = running ? window.setInterval(() => void load(), 2500) : undefined;
    return () => {
      off = true;
      window.clearInterval(timer);
    };
  }, [store, path, running, nudge]);

  async function act(body: Record<string, unknown>) {
    if (!job || busy) return;
    setBusy(true);
    setError("");
    try {
      setJob(await store.call<Detail>("POST", path, { request_id: crypto.randomUUID(), revision: job.revision, ...body }));
      setAsk(null);
    } catch (e) {
      setError(say(e));
      // A refusal often means the job moved on (another tab, a finished run): show where it is now.
      setNudge((n) => n + 1);
    } finally {
      setBusy(false);
    }
  }

  if (!job) {
    return (
      <Page store={store} label="交给工程师" onMenu={onMenu}>
        <Back go={go} />
        {loadError ? <Problem>{loadError}</Problem> : <p className="sub">正在打开…</p>}
      </Page>
    );
  }

  const versions = [...job.versions].sort((a, b) => b.n - a.n);
  const latest = versions[0];
  const linked = list.find((t) => t.id === job.project);
  const who = runnerName(job.runner, cat);
  const canAgain = versions.length > 0 && ["ready", "rejected", "failed", "stopped", "accepted"].includes(job.state);
  const failed = job.state === "ready" && latest?.verdict === "fail";

  return (
    <Page store={store} label={job.name} onMenu={onMenu}>
      <Back go={go} />
      <header className="eng-head">
        <div className="eng-title">
          <h1>{job.name}</h1>
          <Pill state={job.state} verdict={latest?.verdict} />
        </div>
        <p className="eng-goal">{job.goal}</p>
        <p className="sub">
          {who} 接手 · {CHECKS.find((c) => c.id === job.check)?.name ?? "不跑测试"}
          {linked && (
            <>
              {" · "}
              <button className="link-btn" onClick={() => go({ page: "task", id: linked.id })}>
                回到「{linked.title || linked.goal}」
              </button>
            </>
          )}
        </p>
      </header>

      <section className={`eng-status is-${failed ? "bad" : STATE_TONE[job.state] || "plain"}`} aria-live="polite">
        <StatusLine job={job} who={who} latest={latest} />
        <div className="eng-status-act">
          {job.state === "review" && !ask && (
            <button className="btn btn-primary" onClick={() => setAsk({ kind: "run", runner: job.runner, note: "" })}>
              看清楚，再授权
            </button>
          )}
          {job.state === "running" && (
            <button className="btn btn-stop" disabled={busy} onClick={() => void act({ action: "stop" })}>
              <Icon name="stop" size={16} /> 停下
            </button>
          )}
          {(job.state === "failed" || job.state === "stopped") && !ask && (
            <button className="btn btn-soft" onClick={() => setAsk({ kind: versions.length ? "again" : "run", runner: job.runner, note: "" })}>
              重试…
            </button>
          )}
        </div>
      </section>

      {error && <Problem>{error}</Problem>}
      {loadError && <Problem>{loadError}</Problem>}

      {ask && (
        <Authorize
          ask={ask}
          cat={cat}
          catError={catError}
          busy={busy}
          recheck={recheck}
          onCancel={() => setAsk(null)}
          onGo={() =>
            void act(ask.kind === "run" ? { action: "run", authorized: true } : { action: "again", authorized: true, runner: ask.runner, ...(ask.note.trim() ? { note: ask.note.trim() } : {}) })
          }
        />
      )}

      <div className="eng-layout">
        <div className="eng-col">
          {canAgain && !ask && <Again key={job.revision} job={job} cat={cat} onAsk={setAsk} />}
          {versions.length === 0 && <p className="eng-empty">{job.state === "running" ? "正在做第一版，好了会出现在这里。" : "还没有版本。授权后，每做完一轮都会留一版。"}</p>}
          {versions.map((v) => (
            <VersionCard
              key={v.n}
              store={store}
              go={go}
              v={v}
              job={job}
              cat={cat}
              decide={v.n === latest?.n && job.state === "ready"}
              busy={busy}
              linked={linked}
              onAccept={() => void act({ action: "accept" })}
              onReject={() => void act({ action: "reject" })}
            />
          ))}
        </div>
        <aside className="eng-side">
          <Steps job={job} />
          <Files job={job} />
        </aside>
      </div>
    </Page>
  );
}

function StatusLine({ job, who, latest }: { job: Detail; who: string; latest: Version | undefined }) {
  const n = latest ? `第 ${latest.n} 版` : "";
  const taken = job.versions.filter((v) => v.accepted).at(-1)?.n;
  switch (job.state) {
    case "review":
      return (
        <p>
          <strong>副本放好了，还没开始。</strong>看看会交出哪些文件，确认后 {who} 才动手。
        </p>
      );
    case "running":
      return (
        <p>
          <i className="eng-pulse" aria-hidden="true" />
          <strong>{who} 正在副本里做。</strong>可以随时停下，已有的版本都会留着。
        </p>
      );
    case "stopped":
      return (
        <p>
          <strong>已停下。</strong>
          {job.error || "之前的版本都还在。"}
        </p>
      );
    case "failed":
      return (
        <p>
          <strong>这一轮没做完。</strong>
          {job.error || "没有留下原因。"}
        </p>
      );
    case "ready":
      return latest?.verdict === "fail" ? (
        <p>
          <strong>{n}测试没过。</strong>这版不能采用。可以让它再改，或换一位接着做。
        </p>
      ) : (
        <p>
          <strong>{n}交回来了。</strong>看看改了什么，再决定要不要采用。
        </p>
      );
    case "accepted":
      return (
        <p>
          <strong>已采用{taken ? `第 ${taken} 版` : ""}。</strong>可以下载这一版。
        </p>
      );
    case "rejected":
      return (
        <p>
          <strong>这一版没采用。</strong>记录都留着，可以补一句再做。
        </p>
      );
  }
}

function Authorize({ ask, cat, catError, busy, recheck, onCancel, onGo }: {
  ask: Ask;
  cat: Catalog | null;
  catError: string;
  busy: boolean;
  recheck: () => void;
  onCancel: () => void;
  onGo: () => void;
}) {
  const [agreed, setAgreed] = useState(false);
  const info = cat?.runners.find((x) => x.id === ask.runner);
  const who = info?.name || RUNNER_NAME[ask.runner];
  const missing = cat !== null && !info?.available;
  return (
    <section className="card eng-auth" aria-labelledby="eng-auth-title">
      <h2 id="eng-auth-title">{ask.kind === "run" ? `授权 ${who} 开始` : `请 ${who} 再做一版`}</h2>
      {ask.note.trim() && <p className="eng-quote">补充：{ask.note.trim()}</p>}
      <ul className="eng-risks">
        <li>它会在 DQX 所在的机器上读写副本里的文件，也会运行命令和测试。</li>
        <li>你写的要求和副本里的代码，可能会发给它的模型服务。</li>
        <li>费用按它自己的设置和账户算，不用 DQX 的 API Key。</li>
        <li>{ask.runner === "codex" ? "Codex 用那台机器上的登录和全局指令，开始后才能确认账户可用。" : "请先在那台机器上为 DeepSeek Harness 单独完成登录配置。"}</li>
        <li>请只交你信任的代码，先去掉密钥和私密内容。</li>
      </ul>
      {missing && (
        <p className="eng-note">
          DQX 所在的机器上还没找到 {who}。{info?.hint ?? ""} 装好后点
          <button type="button" className="link-btn" onClick={recheck}>
            重新检查
          </button>
          。
        </p>
      )}
      {catError && <Problem>{catError}</Problem>}
      <label className="check-line">
        <input type="checkbox" checked={agreed} onChange={(e) => setAgreed(e.target.checked)} />
        <span>我看过了，这一次由我授权。</span>
      </label>
      <div className="card-actions">
        <button className="btn btn-primary" disabled={!agreed || busy || missing || !cat} onClick={onGo}>
          {busy ? "正在交给它…" : ask.kind === "run" ? "开始" : "再做一版"}
        </button>
        <button className="btn btn-quiet" onClick={onCancel}>
          先不了
        </button>
      </div>
    </section>
  );
}

function Again({ job, cat, onAsk }: { job: Detail; cat: Catalog | null; onAsk: (a: Ask) => void }) {
  const [note, setNote] = useState("");
  const [runner, setRunner] = useState<Runner>(job.runner);
  const [open, setOpen] = useState(job.state === "rejected" || job.state === "failed");
  if (!open) {
    return (
      <button className="link-btn eng-again-link" onClick={() => setOpen(true)}>
        补一句重做，或换人接着做
      </button>
    );
  }
  return (
    <section className="eng-again" aria-labelledby="eng-again-title">
      <h2 id="eng-again-title">再做一版</h2>
      <p className="sub eng-small">从最新一版接着改。之前的版本都会留着。</p>
      <label className="form-field">
        <span className="eng-sr">补充一句</span>
        <textarea rows={2} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)} placeholder="比如：跨天以后日期没变，再看一下。" />
      </label>
      <RunnerChoice value={runner} onChange={setRunner} cat={cat} name="eng-runner-again" />
      <div className="card-actions">
        <button className="btn btn-primary" onClick={() => onAsk({ kind: "again", runner, note })}>
          下一步，确认授权
        </button>
        <button className="btn btn-quiet" onClick={() => setOpen(false)}>
          收起
        </button>
      </div>
    </section>
  );
}

function VersionCard({ store, go, v, job, cat, decide, busy, linked, onAccept, onReject }: {
  store: Store;
  go: Go;
  v: Version;
  job: Detail;
  cat: Catalog | null;
  decide: boolean;
  busy: boolean;
  linked: Task | undefined;
  onAccept: () => void;
  onReject: () => void;
}) {
  const [saving, setSaving] = useState(false);
  const [note, setNote] = useState("");
  const blocked = v.verdict === "fail";

  async function download() {
    setSaving(true);
    setNote("");
    try {
      const out = await store.call<{ name: string; data: string }>("POST", `/jobs/${enc(job.id)}`, { request_id: crypto.randomUUID(), action: "download", version: v.n });
      const bytes = Uint8Array.from(atob(out.data), (c) => c.charCodeAt(0));
      const url = URL.createObjectURL(new Blob([bytes], { type: "application/zip" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = out.name || `${job.name}-v${v.n}.zip`;
      a.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 4000);
    } catch (e) {
      setNote(say(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <article className={`eng-version${v.accepted ? " taken" : ""}`} aria-labelledby={`eng-v${v.n}`}>
      <header className="eng-v-head">
        <div>
          <h3 id={`eng-v${v.n}`}>
            第 {v.n} 版{v.accepted && <span className="eng-pill is-done">已采用</span>}
          </h3>
          <span className="sub">
            {runnerName(v.runner, cat)} 做的 · {formatTime(v.at)}
          </span>
        </div>
        <span className={`eng-pill is-${VERDICT_TONE[v.verdict] || "plain"}`}>{VERDICT[v.verdict]}</span>
      </header>

      {v.note && <p className="eng-quote">补充：{v.note}</p>}
      {v.summary && <p className="eng-v-sum">{v.summary}</p>}

      {v.changes.length ? (
        <div className="eng-changes">
          <p className="sub eng-small">改了 {v.changes.length} 个文件</p>
          {v.changes.map((c) => (
            <details key={c.path} className="eng-diff">
              <summary>
                <span className={`eng-kind kind-${c.kind}`}>{KIND[c.kind]}</span>
                <code>{c.path}</code>
              </summary>
              <Diff text={c.diff} />
            </details>
          ))}
        </div>
      ) : (
        <p className="sub eng-small">这一版没有改文件。</p>
      )}

      {v.test && (
        <details className="eng-diff">
          <summary>测试输出</summary>
          <pre className="eng-pre">{v.test}</pre>
        </details>
      )}

      <div className="card-actions">
        {decide && (
          <>
            <button className="btn btn-primary" disabled={blocked || busy} onClick={onAccept}>
              采用这一版
            </button>
            <button className="btn btn-soft" disabled={busy} onClick={onReject}>
              不采用
            </button>
          </>
        )}
        {v.accepted && (
          <button className="btn btn-primary" disabled={saving} onClick={() => void download()}>
            {saving ? "正在打包…" : "下载这一版"}
          </button>
        )}
      </div>
      {decide && blocked && <p className="sub eng-small">测试没过，不能采用。</p>}
      {note && <Problem>{note}</Problem>}
      <Summary store={store} go={go} job={job} v={v} linked={linked} />
    </article>
  );
}

function Diff({ text }: { text: string }) {
  return (
    <pre className="eng-pre" tabIndex={0} aria-label="改动">
      {text.split("\n").map((l, i) => {
        const kind = l.startsWith("@@") ? "hunk" : l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : "";
        return (
          <span key={i} className={kind && `line-${kind}`}>
            {l}
            {"\n"}
          </span>
        );
      })}
    </pre>
  );
}

/** A code-free account of one version: shown first, then copied or put into the linked task as a source. */
function Summary({ store, go, job, v, linked }: { store: Store; go: Go; job: Detail; v: Version; linked: Task | undefined }) {
  const [text, setText] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState("");
  const where = linked ? linked.title || linked.goal : "";

  async function read() {
    setBusy(true);
    setError("");
    try {
      setText((await store.call<{ text: string }>("POST", `/jobs/${enc(job.id)}`, { request_id: crypto.randomUUID(), action: "summary", version: v.n })).text);
    } catch (e) {
      setError(say(e));
    } finally {
      setBusy(false);
    }
  }

  async function bring() {
    if (!linked || text === null) return;
    setBusy(true);
    const wrong = await store.tasks.change(linked, { action: "attach", sources: [{ type: "text", name: `工程结果 · ${job.name} 第 ${v.n} 版`, text }] });
    setBusy(false);
    setError(wrong ?? "");
    setDone(wrong === null);
  }

  if (done && linked) {
    return (
      <p className="eng-ok eng-small">
        已放进「{where}」的资料。
        <button className="link-btn" onClick={() => go({ page: "task", id: linked.id })}>
          去看看
        </button>
      </p>
    );
  }
  if (text === null) {
    return (
      <div className="eng-summary-open">
        <button className="link-btn" disabled={busy} onClick={() => void read()}>
          {busy ? "正在整理…" : linked ? "带回任务" : "取一段不含代码的摘要"}
        </button>
        {error && <Problem>{error}</Problem>}
      </div>
    );
  }
  return (
    <div className="eng-summary">
      <p className="eng-small">
        <strong>只有下面这段文字</strong>，不附项目文件，请核对。{linked ? `放进「${where}」后，那一页会照它更新。` : "可以带进一件新任务，交出去前你还能改。"}
      </p>
      <pre className="eng-pre eng-text" tabIndex={0}>
        {text}
      </pre>
      {error && <Problem>{error}</Problem>}
      <div className="card-actions">
        {linked ? (
          <button className="btn btn-primary" disabled={busy} onClick={() => void bring()}>
            放进「{where}」
          </button>
        ) : (
          <button className="btn btn-primary" onClick={() => carryToNewTask(go, `看看「${job.name}」第 ${v.n} 版改了什么，接下来要做什么`, `工程结果 · ${job.name} 第 ${v.n} 版`, text)}>
            带进新任务
          </button>
        )}
        <CopyButton text={text} />
        <button className="btn btn-quiet" onClick={() => setText(null)}>
          收起
        </button>
      </div>
    </div>
  );
}

function CopyButton({ text }: { text: string }) {
  const [said, setSaid] = useState("");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setSaid("已复制");
    } catch {
      setSaid("没复制成，选中文字再试");
    }
    window.setTimeout(() => setSaid(""), 2_000);
  };
  return (
    <button className="btn btn-soft" onClick={() => void copy()} aria-live="polite">
      <Icon name="copy" size={16} /> {said || "复制"}
    </button>
  );
}

function Steps({ job }: { job: Detail }) {
  const steps = [...job.steps].sort((a, b) => b.at - a.at).slice(0, 30);
  return (
    <section className="eng-box" aria-labelledby="eng-steps-title">
      <h2 id="eng-steps-title">过程</h2>
      {steps.length === 0 ? (
        <p className="sub eng-small">还没开始。</p>
      ) : (
        <ol className="plain eng-steps">
          {steps.map((s, i) => (
            <li key={`${s.at}-${i}`} className={i === 0 && job.state === "running" ? "now" : undefined}>
              <time>{formatTime(s.at)}</time>
              <span>{s.text}</span>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

function Files({ job }: { job: Detail }) {
  const [all, setAll] = useState(false);
  const shown = all ? job.files : job.files.slice(0, 12);
  return (
    <section className="eng-box" aria-labelledby="eng-files-title">
      <h2 id="eng-files-title">会交给它的</h2>
      <p className="eng-small">你写的目标，加上副本里这 {job.files.length} 个文件。</p>
      <ul className="plain eng-files">
        {shown.map((f) => (
          <li key={f}>
            <code>{f}</code>
          </li>
        ))}
      </ul>
      {job.files.length > 12 && (
        <button className="link-btn eng-small" onClick={() => setAll(!all)}>
          {all ? "收起" : `看全部 ${job.files.length} 个`}
        </button>
      )}
      {job.omitted > 0 && <p className="sub eng-small">另有 {job.omitted} 个文件没放进副本，它看不到。</p>}
      <p className="sub eng-small">{job.project ? "关联的任务内容不会交出去。" : "不含任何任务的内容。"}</p>
    </section>
  );
}
