import { useEffect, useId, useRef, useState, type ChangeEvent, type FormEvent, type ReactNode } from "react";
import { Rejected } from "../api/errors";
import type { Bot } from "../api/types";
import type { Kind, Recipe, Task } from "../api/pages";
import { Face } from "../components/Face";
import { Icon } from "../components/Icon";
import { CAST, memberOf } from "../crew";
import { formatTime } from "../state/describe";
import { requestId, useStoreState, useTasks, type Store } from "../state/store";
import { Page } from "./Page";
import type { Go } from "./Shell";
import "../styles/helpers.css";

// ---- what the server sends (dqx/app/pages/templates.py, kit.py, methods.py) ----------------------

export interface Routine {
  key: string;
  name: string;
  prompt: string;
  schedule: { kind: string; expression?: string; seconds?: number; event?: string };
  supported: boolean;
  reason: string;
  description?: string;
}

interface TemplateCard {
  id: string;
  version: string;
  name: string;
  summary: string;
  examples: string[];
}

interface TemplateBot {
  id: string;
  name: string;
  summary: string;
  instructions: string;
  origin: string;
  version: string;
  requirements: string[];
  routines: Routine[];
}

interface TemplateOffer {
  preview: string;
  bots: TemplateBot[];
  warnings: string[];
  source: string;
  revision: string;
}

export type KitRoutine = { kind: "cron"; expression: string } | { kind: "interval"; seconds: number };

export interface KitRole {
  name: string;
  task: string;
  template?: string;
}

/** A `.dqx-kit.json` file. Nothing else can be in it: the server refuses any other field. */
export interface Kit {
  format: "dqx-kit-1";
  title: string;
  rule: string;
  roles: KitRole[];
  needs: string[];
  sections: Kind[];
  routine?: KitRoutine;
}

interface KitOffer {
  preview: string;
  kit: Kit;
  /** Each role's whole instructions as the friend's bot would get them. */
  roles: { name: string; instructions: string }[];
  warnings: string[];
  installed: boolean;
}

interface InstalledKit {
  id: string;
  title: string;
  names: string[];
  needs: string[];
  team: { lead: string; helpers: string[] };
  recipe: Recipe;
  routine?: Routine;
}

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

export type MethodDraft = Pick<Method, "title" | "rule" | "when" | "except">;

// ---- limits and words ----------------------------------------------------------------------------

/** The server forgets a preview after 15 minutes. */
const PREVIEW_TTL_MS = 15 * 60 * 1000;

interface Shown<T> {
  data: T;
  at: number;
}

const shownNow = <T,>(data: T): Shown<T> => ({ data, at: Date.now() });
const stale = (s: Shown<unknown>): boolean => Date.now() - s.at > PREVIEW_TTL_MS;
const KIT_FILE_MAX = 32 * 1024;
const TEMPLATE_FILE_MAX = 4 * 1024 * 1024;
export const KIT_LIMIT = { title: 60, rule: 600, name: 40, task: 800, roles: 3, needs: 8 } as const;
export const METHOD_LIMIT = { title: 60, rule: 600, when: 120, except: 120 } as const;

export const SECTIONS: Record<Kind, string> = { choice: "几选一", timeline: "时间线", checklist: "清单", draft: "草稿", note: "备注", table: "表格" };

const NEEDS: [string, string][] = [
  ["document", "文档"],
  ["table", "表格"],
  ["text", "文字"],
  ["page", "网页"],
  ["calendar", "日历"],
  ["mail", "邮件"],
  ["weather", "天气"],
  ["feed", "订阅"],
  ["money-desk", "记账本"],
  ["habit-tracker", "打卡本"],
  ["travel-journal", "旅行手帐"],
  ["github", "GitHub"],
];

export function needName(key: string): string {
  return NEEDS.find(([k]) => k === key)?.[1] ?? key;
}

// The server's own neutral roles. A bot's name or persona the owner wrote never prefills a file that leaves.
const LEAD: KitRole = { name: "主笔", task: "整合本次资料和同伴意见，把可直接用的结果写成一页。" };
const PARTNERS: KitRole[] = [
  { name: "核对搭档", task: "独立核对关键条件和出处，指出缺少的依据。" },
  { name: "比较搭档", task: "从代价和可行性复核备选，给出会改变结论的条件。" },
];

// ---- pure helpers --------------------------------------------------------------------------------

/** Characters as the server counts them. */
export function count(s: string): number {
  return Array.from(s).length;
}

export function tags(s: string): string[] {
  return s
    .split(/[,，、;；\n]/)
    .map((v) => v.trim())
    .filter(Boolean);
}

/** Keys sorted, so the file the server exports can be checked against the one the owner saw. */
export function canon(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(canon).join(",")}]`;
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    return `{${Object.keys(o)
      .filter((k) => o[k] !== undefined)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${canon(o[k])}`)
      .join(",")}}`;
  }
  return JSON.stringify(v) ?? "null";
}

export function safeName(s: string): string {
  return s.replace(/[\\/:*?"<>|\s]+/g, " ").trim().slice(0, 40) || "小队";
}

/** In slices: spreading a 4 MiB file into one call overflows the stack. */
export function toBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

function every(seconds: number): string {
  if (seconds % 86400 === 0) return `每 ${seconds / 86400} 天`;
  if (seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`;
  if (seconds % 60 === 0) return `每 ${seconds / 60} 分钟`;
  return `每 ${seconds} 秒`;
}

export function routineText(r: KitRoutine): string {
  return r.kind === "interval" ? `${every(r.seconds)}一次` : `按时间表 ${r.expression}`;
}

export function whenOf(r: Routine): string {
  if (r.description) return r.description;
  const s = r.schedule;
  if (s.kind === "interval" && s.seconds) return every(s.seconds);
  if (s.kind === "cron" && s.expression) return `按时间表 ${s.expression}`;
  return s.event ?? s.kind;
}

/** What is wrong with a kit, in plain words, before the server is asked. */
export function kitProblems(k: Kit): string[] {
  const out: string[] = [];
  if (!k.title.trim() || count(k.title) > KIT_LIMIT.title) out.push(`标题写 1 到 ${KIT_LIMIT.title} 个字。`);
  if (!k.rule.trim() || count(k.rule) > KIT_LIMIT.rule) out.push(`做法写 1 到 ${KIT_LIMIT.rule} 个字。`);
  if (k.roles.length < 1 || k.roles.length > KIT_LIMIT.roles) out.push(`小队要有 1 到 ${KIT_LIMIT.roles} 位。`);
  const seen = new Set<string>();
  k.roles.forEach((r, i) => {
    const name = r.name.trim();
    if (!name || count(r.name) > KIT_LIMIT.name) out.push(`第 ${i + 1} 位的名字写 1 到 ${KIT_LIMIT.name} 个字。`);
    else if (seen.has(name.toLowerCase())) out.push(`有两位都叫「${name}」。`);
    seen.add(name.toLowerCase());
    if (!r.task.trim() || count(r.task) > KIT_LIMIT.task) out.push(`${name || `第 ${i + 1} 位`}的分工写 1 到 ${KIT_LIMIT.task} 个字。`);
  });
  if (k.sections.length < 1) out.push("页面里至少留一种内容。");
  if (k.needs.length > KIT_LIMIT.needs) out.push(`最多带 ${KIT_LIMIT.needs} 种资料。`);
  return out;
}

/** The first thing missing from a 做法, or "" when it can be saved. */
export function methodProblem(d: MethodDraft): string {
  if (!d.title.trim()) return "给这条做法起个名字。";
  if (count(d.title.trim()) > METHOD_LIMIT.title) return `名字最多 ${METHOD_LIMIT.title} 字。`;
  if (!d.rule.trim()) return "写下具体怎么做。";
  if (count(d.rule.trim()) > METHOD_LIMIT.rule) return `做法最多 ${METHOD_LIMIT.rule} 字。`;
  if (tags(d.when).length === 0) return "写下哪些时候用。";
  if (count(d.when.trim()) > METHOD_LIMIT.when) return `适用时候最多 ${METHOD_LIMIT.when} 字。`;
  if (count(d.except.trim()) > METHOD_LIMIT.except) return `例外最多 ${METHOD_LIMIT.except} 字。`;
  return "";
}

/** In use first, newest first. */
export function sortMethods(list: Method[]): Method[] {
  return [...list].sort((a, b) => Number(b.active) - Number(a.active) || b.at - a.at);
}

/** A helper joining the team brings only words this page ships: a cast member's label and line, or a neutral role. */
export function roleFor(bot: string, taken: KitRole[]): KitRole {
  const known = CAST.find((m) => m.name === bot);
  if (known) return { name: known.label, task: known.line };
  return PARTNERS.find((p) => !taken.some((r) => r.name === p.name)) ?? { name: "", task: "" };
}

// ---- small shared pieces --------------------------------------------------------------------------

/** The server words its refusals for the owner; anything else here is the network. */
function say(error: unknown): string {
  if (error instanceof Rejected) return error.error.message || "没办成，再试一次。";
  return "没连上服务器，再试一次。";
}

/** One request id per payload: a retry is the same request, a changed payload a new one. */
function useRequestIds(): (payload: unknown) => string {
  const last = useRef({ key: "", id: "" });
  return (payload) => {
    const key = JSON.stringify(payload);
    if (last.current.key !== key) last.current = { key, id: requestId() };
    return last.current.id;
  };
}

function useLoad<T>(store: Store, path: string) {
  const [state, setState] = useState<{ data: T | null; error: string }>({ data: null, error: "" });
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let live = true;
    store.call<T>("GET", path).then(
      (data) => live && setState({ data, error: "" }),
      (error: unknown) => live && setState((s) => ({ ...s, error: say(error) })),
    );
    return () => {
      live = false;
    };
  }, [store, path, tick]);
  return {
    ...state,
    reload: () => setTick((t) => t + 1),
    update: (change: (data: T) => T) => setState((s) => (s.data === null ? s : { ...s, data: change(s.data) })),
  };
}

function download(name: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "application/json;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function Problem({ text }: { text: string }) {
  if (!text) return null;
  return (
    <p className="card-state bad" role="alert">
      {text}
    </p>
  );
}

function Failed({ text, retry }: { text: string; retry: () => void }) {
  return (
    <p className="card-state bad" role="alert">
      {text}{" "}
      <button className="link-btn" onClick={retry}>
        再试一次
      </button>
    </p>
  );
}

function Notes({ title, items, warn }: { title: string; items: string[]; warn?: boolean }) {
  if (items.length === 0) return null;
  return (
    <div className={warn ? "hp-note warn" : "hp-note"} role={warn ? "note" : undefined}>
      <strong>{title}</strong>
      <ul>
        {items.map((w) => (
          <li key={w}>{w}</li>
        ))}
      </ul>
    </div>
  );
}

function Fields({ rows }: { rows: [string, ReactNode][] }) {
  return (
    <dl className="fields">
      {rows.map(([label, value]) => (
        <div className="field" key={label}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function Full({ label, text }: { label: string; text: string }) {
  return (
    <details className="more">
      <summary>
        {label}（{count(text)} 字）
      </summary>
      <pre className="field-pre">{text || "没有写。"}</pre>
    </details>
  );
}

// ---- 添加助手 ----------------------------------------------------------------------------------------

/** Past this many, a group shows its first few and keeps the rest one click away. */
const GROUP_MAX = 5;

type Incoming = (Shown<TemplateOffer> & { kind: "template"; label: string }) | (Shown<KitOffer> & { kind: "kit"; file: string });

/** 添加助手: the ones that come with DQX, the templates, one of your own, and a friend's file. */
export function AddPage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const [incoming, setIncoming] = useState<Incoming | null>(null);
  const [busy, setBusy] = useState("");
  const [problem, setProblem] = useState("");
  const file = useRef<HTMLInputElement>(null);
  const rid = useRequestIds();

  const run = async (key: string, work: () => Promise<void>) => {
    setBusy(key);
    setProblem("");
    try {
      await work();
    } catch (error) {
      setProblem(say(error));
    } finally {
      setBusy("");
    }
  };

  const lookTemplate = (body: object, label: string, key: string) =>
    run(key, async () => setIncoming({ ...shownNow(await store.call<TemplateOffer>("POST", "/templates/preview", body)), kind: "template", label }));

  // A friend's file is either a team (.dqx-kit.json) or a template bundle (.json or .zip); what is inside decides.
  const pick = async (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    setProblem("");
    const bytes = new Uint8Array(await f.arrayBuffer());
    let text = "";
    try {
      text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    } catch {
      text = "";
    }
    if (isKit(text)) {
      if (f.size > KIT_FILE_MAX) return setProblem("这个文件太大了。小队文件不超过 32 KB。");
      await run("file", async () => setIncoming({ ...shownNow(await store.call<KitOffer>("POST", "/kits/preview", { payload: text })), kind: "kit", file: f.name }));
      return;
    }
    if (f.size > TEMPLATE_FILE_MAX) return setProblem("这个文件太大了。模板不超过 4 MiB。");
    await lookTemplate({ payload: toBase64(bytes) }, f.name, "file");
  };

  const install = (o: Incoming) => {
    if (stale(o)) {
      setIncoming(null);
      setProblem("预览放太久了，请再看一遍。");
      return;
    }
    void run("install", async () => {
      let first: string | undefined;
      if (o.kind === "template") {
        const bots = await store.call<NewBot[]>("POST", "/templates/install", { preview: o.data.preview, request_id: rid(o.data.preview) });
        first = bots[0]?.name;
      } else {
        const done = await store.call<InstalledKit>("POST", "/kits/install", { preview: o.data.preview, request_id: rid(o.data.preview) });
        first = done.team.lead;
      }
      setIncoming(null);
      await store.rosterChanged().catch(() => undefined);
      if (first) go({ page: "bot", id: first });
    });
  };

  if (incoming) {
    const n = incoming.kind === "template" ? incoming.data.bots.length : incoming.data.kit.roles.length;
    return (
      <Page store={store} label="添加助手" onMenu={onMenu}>
        <h1>添加助手</h1>
        {incoming.kind === "template" ? <TemplatePreview offer={incoming.data} /> : <KitPreview offer={incoming.data} file={incoming.file} />}
        <Problem text={problem} />
        <div className="card-actions">
          <button className="btn btn-primary" disabled={busy !== "" || n === 0} onClick={() => install(incoming)}>
            {busy === "install" ? "正在装…" : `装上 ${n} 位`}
          </button>
          <button className="btn btn-soft" disabled={busy !== ""} onClick={() => setIncoming(null)}>
            先不装
          </button>
        </div>
      </Page>
    );
  }

  return (
    <Page store={store} label="添加助手" onMenu={onMenu}>
      <h1>添加助手</h1>
      <Ready store={store} go={go} />
      <Templates store={store} busy={busy} look={lookTemplate} />
      <Problem text={problem} />
      <div className="card-actions add-more">
        <button className="btn btn-soft" onClick={() => go({ page: "new-bot" })}>
          <Icon name="plus" /> 自己建一个
        </button>
        <input ref={file} type="file" accept=".json,.zip,application/json,application/zip" hidden onChange={(e) => void pick(e)} />
        <button className="btn btn-soft" disabled={busy !== ""} onClick={() => file.current?.click()}>
          {busy === "file" ? "正在读…" : "导入朋友分享的"}
        </button>
      </div>
      <Kits store={store} go={go} />
    </Page>
  );
}

/** Whether a file is a team file and not a template bundle. */
export function isKit(text: string): boolean {
  try {
    const v: unknown = JSON.parse(text);
    return typeof v === "object" && v !== null && (v as { format?: unknown }).format === "dqx-kit-1";
  } catch {
    return false;
  }
}

/** The helpers that come with DQX and are not added yet. Adding one opens its card. */
function Ready({ store, go }: { store: Store; go: Go }) {
  const bots = useStoreState(store, (s) => s.bots);
  const [busy, setBusy] = useState("");
  const [failed, setFailed] = useState(false);
  const missing = CAST.filter((m) => !bots.some((b) => b.name === m.name));
  if (bots.length === 0 || missing.length === 0) return null;
  const hire = (names: string[]) => {
    setBusy(names.length > 1 ? "all" : (names[0] ?? ""));
    setFailed(false);
    store.hire(names).then(
      () => {
        setBusy("");
        if (names.length === 1 && names[0]) go({ page: "bot", id: names[0] });
      },
      () => {
        setBusy("");
        setFailed(true);
      },
    );
  };
  return (
    <section className="add-sec">
      <div className="section-head">
        <h2>现成的</h2>
        {missing.length > 1 && (
          <button className="btn btn-soft" disabled={busy !== ""} onClick={() => hire(missing.map((m) => m.name))}>
            {busy === "all" ? "正在加…" : "全部加上"}
          </button>
        )}
      </div>
      <ul className="plain add-list">
        {missing.map((m) => (
          <li key={m.name} className="add-row">
            <Face bot={m.name} size={44} />
            <span className="add-main">
              <strong>{m.label}</strong>
              <span className="add-line">{m.line}</span>
            </span>
            <button className="btn btn-soft" disabled={busy !== ""} aria-label={`添加${m.label}`} onClick={() => hire([m.name])}>
              {busy === m.name ? "正在加…" : "添加"}
            </button>
          </li>
        ))}
      </ul>
      {failed && (
        <p className="card-state bad" role="alert">
          没加成，再点一次。
        </p>
      )}
    </section>
  );
}

interface NewBot {
  name: string;
  persona: string;
}

/** Nuphos templates: a name, one line, 添加. 添加 shows everything that would be installed first. */
function Templates({ store, busy, look }: { store: Store; busy: string; look: (body: object, label: string, key: string) => Promise<void> }) {
  const catalog = useLoad<{ templates: TemplateCard[] }>(store, "/templates");
  const [all, setAll] = useState(false);
  const list = catalog.data?.templates ?? [];
  if (catalog.data && list.length === 0) return null;
  const shown = all ? list : list.slice(0, GROUP_MAX);
  return (
    <section className="add-sec">
      <h2>模板</h2>
      {catalog.error && !catalog.data && <Failed text={catalog.error} retry={catalog.reload} />}
      <ul className="plain add-list">
        {shown.map((t) => (
          <li key={t.id} className="add-row">
            <span className="add-main">
              <strong>{t.name}</strong>
              <span className="add-line">{t.summary}</span>
            </span>
            <button className="btn btn-soft" disabled={busy !== ""} aria-label={`添加${t.name}`} onClick={() => void look({ id: t.id }, t.name, t.id)}>
              {busy === t.id ? "正在打开…" : "添加"}
            </button>
          </li>
        ))}
      </ul>
      {!all && list.length > GROUP_MAX && (
        <button className="link-btn" onClick={() => setAll(true)}>
          {`再看 ${list.length - GROUP_MAX} 个`}
        </button>
      )}
    </section>
  );
}

/** Everything a template would install: each helper's whole instructions and routines, and what to watch out for. */
function TemplatePreview({ offer }: { offer: TemplateOffer }) {
  return (
    <>
      <Notes title="需要留意" items={offer.warnings} warn />
      {offer.bots.map((b) => (
        <article key={b.id} className="card hp-bot">
          <header className="hp-bot-head">
            <Face bot={b.id} size={44} />
            <div>
              <h3>{b.name}</h3>
              <span className="sub">{b.summary}</span>
            </div>
          </header>
          <Fields
            rows={[
              ["要连", b.requirements.length > 0 ? b.requirements.join("、") : "不用"],
              ["定时任务", b.routines.length > 0 ? `${b.routines.length} 个，装上后关着` : "没有"],
            ]}
          />
          {b.routines.length > 0 && (
            <ul className="plain hp-routines">
              {b.routines.map((r) => (
                <li key={r.key}>
                  <div className="hp-routine-head">
                    <strong>{r.name}</strong>
                    <span className="job-tag">{whenOf(r)}</span>
                    {!r.supported && <span className="job-tag">这里跑不了</span>}
                  </div>
                  <Full label="要做的事" text={r.prompt} />
                </li>
              ))}
            </ul>
          )}
          <Full label="全部说明" text={b.instructions} />
        </article>
      ))}
    </>
  );
}

function KitPreview({ offer, file }: { offer: KitOffer; file: string }) {
  return (
    <>
      <p className="sub hp-source">
        {file}
        {offer.installed ? " · 装过了" : ""}
      </p>
      <div className="card hp-incoming">
        <KitView offer={offer} />
      </div>
    </>
  );
}

/** A bot's card, or only its name when the directory does not have it: deleted since, or not read again yet. */
function BotLink({ store, go, bot, label, tag }: { store: Store; go: Go; bot: string; label: string; tag?: string }) {
  const here = useStoreState(store, (s) => s.bots.some((b) => b.name === bot));
  const inner = (
    <>
      <Face bot={bot} size={30} />
      <span>{label}</span>
      {tag && <span className="job-tag">{tag}</span>}
    </>
  );
  if (!here) {
    return (
      <span className="hp-member gone">
        {inner}
        <span className="job-tag">不在了</span>
      </span>
    );
  }
  return (
    <button className="hp-member" aria-label={`看看${label}`} onClick={() => go({ page: "bot", id: bot })}>
      {inner}
    </button>
  );
}

// ---- teams from friends --------------------------------------------------------------------------

function KitView({ offer }: { offer: KitOffer }) {
  const k = offer.kit;
  return (
    <>
      <h3 className="hp-kit-title">{k.title}</h3>
      <p className="hp-text">{k.rule}</p>
      <Notes title="留意一下" items={offer.warnings} warn />
      <ol className="plain hp-roles">
        {k.roles.map((r, i) => (
          <li key={`${i}-${r.name}`} className="hp-role">
            <div className="hp-role-head">
              <strong>{r.name}</strong>
              <span className="job-tag">{i === 0 ? "领头" : "帮手"}</span>
            </div>
            <p className="hp-text">{r.task}</p>
            <Full label="全部说明" text={offer.roles.find((x) => x.name === r.name)?.instructions ?? offer.roles[i]?.instructions ?? ""} />
          </li>
        ))}
      </ol>
      <Fields
        rows={[
          ["要准备", k.needs.length > 0 ? k.needs.map(needName).join("、") : "不用"],
          ["页面", k.sections.map((s) => SECTIONS[s]).join("、")],
          ["定时", k.routine ? `${routineText(k.routine)}，装上后关着` : "没有"],
        ]}
      />
    </>
  );
}

export function useInstalledKits(store: Store) {
  return useLoad<InstalledKit[]>(store, "/kits");
}

/** Teams installed from a friend's file. Folded: the helpers themselves are in the list on the left. */
function Kits({ store, go }: { store: Store; go: Go }) {
  const kits = useInstalledKits(store);
  if (!kits.data || kits.data.length === 0) return null;
  return (
    <details className="more add-kits">
      <summary>装过的小队 {kits.data.length}</summary>
      <ul className="plain hp-list">
        {kits.data.map((k) => (
          <KitCard key={k.id} store={store} kit={k} go={go} />
        ))}
      </ul>
    </details>
  );
}

function KitCard({ store, kit, go }: { store: Store; kit: InstalledKit; go: Go }) {
  const members = [kit.team.lead, ...kit.team.helpers];
  return (
    <li className="card hp-kit">
      <div>
        <strong>{kit.title}</strong>
        <span className="sub">
          {members.length} 位{kit.needs.length > 0 ? ` · 要准备${kit.needs.map(needName).join("、")}` : ""}
        </span>
      </div>
      <ul className="plain hp-members">
        {members.map((bot, i) => (
          <li key={bot}>
            <BotLink store={store} go={go} bot={bot} label={kit.names[i] ?? memberOf(bot).label} tag={i === 0 ? "领头" : "帮手"} />
          </li>
        ))}
      </ul>
      <details className="more">
        <summary>看清单</summary>
        <Fields
          rows={[
            ["页面", kit.recipe.sections.map((s) => SECTIONS[s]).join("、")],
            ["要准备", kit.needs.length > 0 ? kit.needs.map(needName).join("、") : "不用准备"],
            ["定时", kit.routine ? `${kit.routine.name}，没有打开` : "没有"],
          ]}
        />
        {kit.routine?.description && <span className="sub">{kit.routine.description}</span>}
        <pre className="field-pre">{kit.recipe.instructions}</pre>
      </details>
    </li>
  );
}

// ---- sending a team ------------------------------------------------------------------------------

/** `from` is which helper a role was filled from; it stays on this page. */
type RoleForm = KitRole & { from?: string };
type KitForm = Omit<Kit, "format" | "roles" | "routine"> & { roles: RoleForm[] };

const blankKit = (): KitForm => ({ title: "", rule: "", roles: [{ ...LEAD }], needs: [], sections: ["note"] });

/** Exactly the fields the server takes. */
export function kitOf(form: KitForm, routine: KitRoutine | null): Kit {
  return {
    format: "dqx-kit-1",
    title: form.title,
    rule: form.rule,
    roles: form.roles.map(({ name, task, template }) => (template ? { name, task, template } : { name, task })),
    needs: form.needs,
    sections: form.sections,
    ...(routine ? { routine } : {}),
  };
}

const flip = <T,>(list: T[], v: T): T[] => (list.includes(v) ? list.filter((x) => x !== v) : [...list, v]);

/** 分享给朋友 from a helper's card: the team file starts with that helper in the lead. */
export function SharePage({ store, bot, onMenu }: { store: Store; bot: string | undefined; onMenu: () => void }) {
  return (
    <Page store={store} label="分享给朋友" onMenu={onMenu}>
      <h1>分享给朋友</h1>
      <Send key={bot ?? ""} store={store} seed={bot} />
    </Page>
  );
}

function Send({ store, seed }: { store: Store; seed?: string | undefined }) {
  const bots = useStoreState(store, (s) => s.bots);
  const lead = useStoreState(store, (s) => s.threads.main?.bot ?? "dqx");
  const { list: tasks } = useTasks(store);
  const helpers = bots.filter((b) => b.name !== lead);
  const ready = tasks.filter((t) => !t.archived && t.status === "ready");
  const [form, setForm] = useState<KitForm>(() => (seed ? { ...blankKit(), roles: [{ name: memberOf(seed).label, task: memberOf(seed).line, from: seed }] } : blankKit()));
  const [from, setFrom] = useState("");
  const [optional, setOptional] = useState<KitRoutine | null>(null);
  const [withTime, setWithTime] = useState(false);
  const [shown, setShown] = useState<Shown<KitOffer> | null>(null);
  const [busy, setBusy] = useState<"" | "draft" | "look" | "save">("");
  const [problem, setProblem] = useState("");
  const [saved, setSaved] = useState("");
  const kit = kitOf(form, withTime ? optional : null);
  const issues = kitProblems(kit);
  const edit = (change: (f: KitForm) => KitForm) => {
    setForm(change);
    setProblem("");
  };

  // Only the page's structure, its closed-vocabulary method and neutral roles for its team come back; nothing the task holds.
  const fill = async (id: string) => {
    setFrom(id);
    setOptional(null);
    setWithTime(false);
    const task = tasks.find((t) => t.id === id);
    if (!task) return;
    setBusy("draft");
    setProblem("");
    try {
      const d = await store.call<{ kit: Kit; optionalRoutine?: KitRoutine }>("POST", "/kits/draft", { project: task.id, revision: task.revision });
      edit((f) => ({ ...f, title: d.kit.title, rule: d.kit.rule, roles: d.kit.roles, needs: d.kit.needs, sections: d.kit.sections }));
      setOptional(d.optionalRoutine ?? d.kit.routine ?? null);
    } catch (error) {
      setProblem(say(error));
    } finally {
      setBusy("");
    }
  };

  const look = async () => {
    if (issues.length > 0) return;
    setBusy("look");
    setProblem("");
    try {
      setShown(shownNow(await store.call<KitOffer>("POST", "/kits/preview", { kit })));
      setSaved("");
    } catch (error) {
      setProblem(say(error));
    } finally {
      setBusy("");
    }
  };

  const save = async (s: Shown<KitOffer>) => {
    if (stale(s)) {
      setShown(null);
      setProblem("预览放太久了，请再看一遍。");
      return;
    }
    setBusy("save");
    setProblem("");
    try {
      const file = await store.call<Kit>("POST", "/kits/export", { preview: s.data.preview });
      if (canon(file) !== canon(s.data.kit)) {
        setShown(null);
        setProblem("导出的文件和你看过的不一样，没有下载。请再看一遍。");
        return;
      }
      const name = `${safeName(file.title)}.dqx-kit.json`;
      download(name, JSON.stringify(file, null, 2) + "\n");
      setSaved(name);
    } catch (error) {
      setProblem(say(error));
    } finally {
      setBusy("");
    }
  };

  if (shown) {
    return (
      <section className="hp-sec" aria-label="朋友会收到的内容">
        <h2>朋友会收到这些</h2>
        <div className="card">
          <KitView offer={shown.data} />
          <details className="more">
            <summary>文件原文</summary>
            <pre className="field-pre">{JSON.stringify(shown.data.kit, null, 2)}</pre>
          </details>
        </div>
        <Problem text={problem} />
        {saved ? (
          <p className="hp-ok" role="status">
            已存到下载：{saved}。把它发给朋友就行。
          </p>
        ) : null}
        <div className="card-actions">
          <button className="btn btn-primary" disabled={busy !== ""} onClick={() => void save(shown)}>
            {busy === "save" ? "正在导出…" : "就这份，下载"}
          </button>
          <button className="btn btn-soft" disabled={busy !== ""} onClick={() => setShown(null)}>
            再改改
          </button>
        </div>
      </section>
    );
  }

  return (
    <section className="hp-sec">
      <div className="bot-form hp-form">
        {ready.length > 0 && (
          <label className="form-field">
            <span>照一件任务填（可不选）</span>
            <select value={from} disabled={busy !== ""} onChange={(e) => void fill(e.target.value)}>
              <option value="">不用</option>
              {ready.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.title || t.goal}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="form-field">
          <span>
            标题 {count(form.title) > KIT_LIMIT.title * 0.8 && <small className="hp-count">{count(form.title)}/{KIT_LIMIT.title}</small>}
          </span>
          <input value={form.title} maxLength={KIT_LIMIT.title} placeholder="比如：周末出行小队" onChange={(e) => edit((f) => ({ ...f, title: e.target.value }))} />
        </label>
        <label className="form-field">
          <span>
            你希望朋友怎么做 {count(form.rule) > KIT_LIMIT.rule * 0.8 && <small className="hp-count">{count(form.rule)}/{KIT_LIMIT.rule}</small>}
          </span>
          <textarea rows={4} value={form.rule} maxLength={KIT_LIMIT.rule} placeholder="比如：先列出每家酒店的总价，再找报价里漏掉的条件。" onChange={(e) => edit((f) => ({ ...f, rule: e.target.value }))} />
        </label>

        <Roles helpers={helpers} roles={form.roles} onChange={(roles) => edit((f) => ({ ...f, roles }))} />

        <div className="form-field">
          <span>朋友要准备的资料</span>
          <div className="hp-chips" role="group" aria-label="朋友要准备的资料">
            {NEEDS.map(([key, label]) => {
              const on = form.needs.includes(key);
              return (
                <button key={key} className="hp-chip" aria-pressed={on} disabled={!on && form.needs.length >= KIT_LIMIT.needs} onClick={() => edit((f) => ({ ...f, needs: flip(f.needs, key) }))}>
                  {label}
                </button>
              );
            })}
          </div>
        </div>

        <div className="form-field">
          <span>页面里放什么</span>
          <div className="hp-chips" role="group" aria-label="页面里放什么">
            {(Object.keys(SECTIONS) as Kind[]).map((k) => (
              <button key={k} className="hp-chip" aria-pressed={form.sections.includes(k)} onClick={() => edit((f) => ({ ...f, sections: flip(f.sections, k) }))}>
                {SECTIONS[k]}
              </button>
            ))}
          </div>
        </div>

        {optional && (
          <label className="check-line">
            <input type="checkbox" checked={withTime} onChange={(e) => setWithTime(e.target.checked)} />
            <span>
              带上定时：{routineText(optional)}
            </span>
          </label>
        )}

        {issues.length > 0 && (
          <ul className="hp-issues" aria-live="polite">
            {issues.map((x) => (
              <li key={x}>{x}</li>
            ))}
          </ul>
        )}
        <Problem text={problem} />
        <div className="card-actions">
          <button className="btn btn-primary" disabled={busy !== "" || issues.length > 0} onClick={() => void look()}>
            {busy === "look" ? "正在整理…" : "下一步"}
          </button>
        </div>
      </div>
    </section>
  );
}

/** Who does what. A role filled from one of the owner's helpers remembers which, so that chip goes away. */
function Roles({ roles, helpers, onChange }: { roles: RoleForm[]; helpers: Bot[]; onChange: (roles: RoleForm[]) => void }) {
  const chosen = roles.map((r) => r.from);
  const free = helpers.filter((b) => !chosen.includes(b.name));
  const set = (i: number, part: "name" | "task", value: string) => onChange(roles.map((r, j) => (j === i ? { ...r, [part]: value } : r)));
  return (
    <div className="form-field">
      <span>谁做什么</span>
      <ol className="plain hp-roles">
        {roles.map((r, i) => (
          <li key={i} className="hp-role">
            <div className="hp-role-head">
              <input className="card-note" value={r.name} maxLength={KIT_LIMIT.name} aria-label={`第 ${i + 1} 位的名字`} onChange={(e) => set(i, "name", e.target.value)} />
              <span className="job-tag">{i === 0 ? "领头" : "帮手"}</span>
              {i > 0 && (
                <button className="icon-btn" aria-label={`不带${r.name || `第 ${i + 1} 位`}`} onClick={() => onChange(roles.filter((_, j) => j !== i))}>
                  <Icon name="x" size={16} />
                </button>
              )}
            </div>
            <textarea className="card-note" rows={2} value={r.task} maxLength={KIT_LIMIT.task} aria-label={`${r.name || `第 ${i + 1} 位`}的分工`} onChange={(e) => set(i, "task", e.target.value)} />
          </li>
        ))}
      </ol>
      {roles.length < KIT_LIMIT.roles && (
        <div className="hp-chips" role="group" aria-label="再加一位">
          {free.map((b) => (
            <button key={b.name} className="hp-chip" onClick={() => onChange([...roles, { ...roleFor(b.name, roles), from: b.name }])}>
              + {memberOf(b.name).label}
            </button>
          ))}
          <button className="hp-chip" onClick={() => onChange([...roles, roleFor("", roles)])}>
            + 另写一位
          </button>
        </div>
      )}
    </div>
  );
}

// ---- 做法 ----------------------------------------------------------------------------------------------

export function Methods({ store, go }: { store: Store; go: Go }) {
  const methods = useLoad<Method[]>(store, "/methods");
  const { list: tasks, loaded } = useTasks(store);
  const [editing, setEditing] = useState<Method | "new" | null>(null);
  const [note, setNote] = useState("");
  const keep = (m: Method, said: string) => {
    methods.update((list) => [m, ...list.filter((x) => x.id !== m.id)]);
    setEditing(null);
    setNote(said);
  };
  const sorted = methods.data ? sortMethods(methods.data) : null;
  return (
    <section className="hp-sec">
      <div className="section-head">
        <h2>你认可过的做法</h2>
        {editing === null && (
          <button
            className="btn btn-soft"
            onClick={() => {
              setEditing("new");
              setNote("");
            }}
          >
            <Icon name="plus" /> 写一条新的
          </button>
        )}
      </div>
      {editing === "new" && <MethodForm store={store} go={go} base={null} tasks={tasks} loaded={loaded} onSaved={(m) => keep(m, "存好了。")} onCancel={() => setEditing(null)} />}
      {note && (
        <p className="hp-ok" role="status">
          {note}
        </p>
      )}
      {methods.error && !methods.data && <Failed text={methods.error} retry={methods.reload} />}
      {!sorted && !methods.error && <p className="sub">正在读…</p>}
      {sorted?.length === 0 && <p className="sub">还没有。写下第一条后会出现在这里。</p>}
      {sorted && sorted.length > 0 && (
        <>
          <p className="sub hp-tally">{sorted.filter((m) => m.active).length} 条在用</p>
          <ul className="plain hp-methods">
            {sorted.map((m) => (
              <MethodItem
                key={m.id}
                store={store}
                method={m}
                task={tasks.find((t) => t.id === m.project)}
                form={
                  editing !== null && editing !== "new" && editing.id === m.id ? (
                    <MethodForm store={store} go={go} base={m} tasks={tasks} loaded={loaded} onSaved={(saved) => keep(saved, `已存为第 ${saved.version} 版。`)} onCancel={() => setEditing(null)} />
                  ) : null
                }
                go={go}
                onEdit={() => {
                  setEditing(m);
                  setNote("");
                }}
                onStopped={(saved) => keep(saved, `「${saved.title}」停用了。`)}
              />
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

/** While the owner edits, the form takes the item's place, so it opens where they clicked. */
function MethodItem({ store, method: m, task, form, go, onEdit, onStopped }: {
  store: Store;
  method: Method;
  task: Task | undefined;
  form: ReactNode;
  go: Go;
  onEdit: () => void;
  onStopped: (m: Method) => void;
}) {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const rid = useRequestIds();
  const stop = async () => {
    const body = { id: m.id, version: m.version, active: false };
    setBusy(true);
    setProblem("");
    try {
      onStopped(await store.call<Method>("POST", "/methods", { request_id: rid(body), ...body }));
    } catch (error) {
      setProblem(say(error));
      setBusy(false);
    }
  };
  if (form) return <li className="hp-method">{form}</li>;
  return (
    <li className={m.active ? "hp-method" : "hp-method off"}>
      <details>
        <summary>
          <strong>{m.title}</strong>
          <span className="sub">
            第 {m.version} 版 · {formatTime(m.at)}
            {m.active ? "" : " · 已停用"}
          </span>
        </summary>
        <div className="hp-method-body">
          <p className="hp-text">{m.rule}</p>
          <Fields
            rows={[
              ["哪些时候用", <Tags text={m.when} />],
              ["什么时候不用", m.except.trim() ? <Tags text={m.except} /> : "没写"],
              ["当时的例子", m.example.trim() || "没记下"],
            ]}
          />
          <Problem text={problem} />
          <div className="card-actions">
            {task && (
              <button className="link-btn hp-link" onClick={() => go({ page: "task", id: task.id })}>
                看那件任务
              </button>
            )}
            {m.active && !asking && (
              <>
                <button className="btn btn-soft" disabled={busy} onClick={onEdit}>
                  修改
                </button>
                <button className="btn btn-soft" disabled={busy} onClick={() => setAsking(true)}>
                  停用
                </button>
              </>
            )}
          </div>
          {m.active && asking && (
            <div className="hp-confirm" role="group" aria-label="确认停用">
              <span className="sub">停用后不能再打开，也不能再改，只留在这里给你看。</span>
              <span className="set-actions">
                <button className="btn btn-deny" disabled={busy} onClick={() => void stop()}>
                  {busy ? "正在停用…" : "停用"}
                </button>
                <button className="btn btn-soft" disabled={busy} onClick={() => setAsking(false)}>
                  留着
                </button>
              </span>
            </div>
          )}
        </div>
      </details>
    </li>
  );
}

function Tags({ text, id }: { text: string; id?: string }) {
  return (
    <ul className="plain hp-tags" id={id}>
      {tags(text).map((t, i) => (
        <li key={i}>{t}</li>
      ))}
    </ul>
  );
}

const EMPTY_METHOD: MethodDraft = { title: "", rule: "", when: "", except: "" };

function clip(s: string, n: number): string {
  const t = s.replace(/\s+/g, " ").trim();
  return count(t) > n ? Array.from(t).slice(0, n).join("") + "…" : t;
}

/**
 * The server keeps a 做法 with the task it came from as its example, and wants that task's
 * current revision with every save. Editing can move the example to another task.
 */
function MethodForm({ store, go, base, tasks, loaded, onSaved, onCancel }: {
  store: Store;
  go: Go;
  base: Method | null;
  tasks: Task[];
  loaded: boolean;
  onSaved: (m: Method) => void;
  onCancel: () => void;
}) {
  // Until the owner picks, the example is the method's own task while it is still there.
  const [picked, setPicked] = useState<string | null>(null);
  const [draft, setDraft] = useState<MethodDraft>(base ? { title: base.title, rule: base.rule, when: base.when, except: base.except } : EMPTY_METHOD);
  const [tried, setTried] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const rid = useRequestIds();
  const fid = useId();
  const own = base && tasks.some((t) => t.id === base.project) ? base.project : undefined;
  const project = picked ?? own ?? tasks[0]?.id ?? "";
  const task = tasks.find((t) => t.id === project);
  const invalid = methodProblem(draft);
  const moved = base !== null && loaded && own === undefined;
  const edits = !base && task ? task.changes.filter((c) => c.kind === "changed" || c.kind === "added").slice(0, 4) : [];

  const set = (k: keyof MethodDraft) => (v: string) => {
    setDraft((d) => ({ ...d, [k]: v }));
    setProblem("");
  };

  const startFrom = (before: string, after: string, title: string) =>
    setDraft((d) =>
      d.rule.trim()
        ? d
        : {
            ...d,
            title: d.title || clip(title, 24),
            rule: before.trim() ? `像这次把「${clip(before, 30)}」改成「${clip(after, 30)}」那样，` : `像这次加上「${clip(after, 40)}」那样，`,
          },
    );

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setTried(true);
    if (invalid || busy || !task) return;
    const body = {
      project: task.id,
      revision: task.revision,
      title: draft.title.trim(),
      rule: draft.rule.trim(),
      when: draft.when.trim(),
      except: draft.except.trim(),
      ...(base ? { id: base.id, version: base.version } : {}),
    };
    setBusy(true);
    setProblem("");
    try {
      onSaved(await store.call<Method>("POST", "/methods", { request_id: rid(body), ...body }));
    } catch (error) {
      // A newer revision of the task: the list follows it, so saving again goes through.
      setProblem(error instanceof Rejected && error.status === 409 ? "那件任务刚更新过，再存一次就好。" : say(error));
      setBusy(false);
    }
  };

  return (
    <form className="card hp-method-form" onSubmit={(e) => void save(e)} noValidate aria-labelledby={`${fid}h`}>
      <h3 id={`${fid}h`}>{base ? `改「${base.title}」` : "写一条新的做法"}</h3>
      <span className="sub">{base ? "存下后算新的一版，下面选的任务会成为它的新例子。" : "用你的话写下来，拿一件任务当例子。"}</span>
      {!loaded ? (
        <p className="sub">正在读任务…</p>
      ) : tasks.length === 0 ? (
        <p className="hp-note">
          做法要拿一件任务当例子，现在还没有任务。{" "}
          <button type="button" className="link-btn" onClick={() => go({ page: "new" })}>
            去建一件
          </button>
        </p>
      ) : (
        <label className="form-field">
          <span>拿哪件任务当例子</span>
          <select value={project} onChange={(e) => setPicked(e.target.value)}>
            {tasks.map((t) => (
              <option key={t.id} value={t.id}>
                {t.title || t.goal}
              </option>
            ))}
          </select>
          {moved && <span className="sub">原来那件任务已经不在了，换一件当例子。</span>}
        </label>
      )}
      {edits.length > 0 && (
        <div className="form-field">
          <span>从这件任务改过的地方写起</span>
          <ul className="plain hp-edits">
            {edits.map((c) => (
              <li key={c.id}>
                <button type="button" className="hp-edit" onClick={() => startFrom(c.before, c.after, c.title)}>
                  <strong>{c.title}</strong>
                  {c.before.trim() && <s>{clip(c.before, 42)}</s>}
                  <span>{clip(c.after, 42)}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
      <Field label="叫什么" max={METHOD_LIMIT.title} value={draft.title} onChange={set("title")} show={tried} hint="短一点，下次一眼认得出。" placeholder="带老人出门先看电梯" />
      <Field
        label="具体怎么做"
        max={METHOD_LIMIT.rule}
        value={draft.rule}
        onChange={set("rule")}
        show={tried}
        area
        hint="写成完整的一句话，带上理由。"
        placeholder="比如：带爸妈出门，车站优先选有电梯的出口，一天最多换乘一次，宁可多走一段平路。"
      />
      <Field label="哪些时候用" max={METHOD_LIMIT.when} value={draft.when} onChange={set("when")} show={tried} list hint="用逗号或顿号分开。" placeholder="带老人出行、全家旅行" />
      <Field label="什么时候不用" max={METHOD_LIMIT.except} value={draft.except} onChange={set("except")} show={false} list optional hint="没有可以不填。" placeholder="独自出差" />
      {tried && invalid && <Problem text={invalid} />}
      <Problem text={problem} />
      <div className="card-actions">
        <button type="submit" className="btn btn-primary" disabled={busy || !task}>
          {busy ? "正在存…" : base ? `存为第 ${base.version + 1} 版` : "存下这条"}
        </button>
        <button type="button" className="btn btn-soft" disabled={busy} onClick={onCancel}>
          不改了
        </button>
      </div>
    </form>
  );
}

function Field({ label, max, value, onChange, show, hint, placeholder, area, list, optional }: {
  label: string;
  max: number;
  value: string;
  onChange: (v: string) => void;
  show: boolean;
  hint: string;
  placeholder: string;
  area?: boolean;
  list?: boolean;
  optional?: boolean;
}) {
  const id = useId();
  const n = count(value.trim());
  const bad = (show && !optional && n === 0) || n > max;
  const common = { id, value, placeholder, "aria-invalid": bad, "aria-describedby": `${id}h`, onChange: (e: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => onChange(e.target.value) };
  return (
    <div className="form-field hp-field">
      <label htmlFor={id}>
        {label}
        {optional && <em className="hp-opt">可不填</em>}
        <small className={n > max ? "hp-count over" : "hp-count"}>
          {n}/{max}
        </small>
      </label>
      {area ? <textarea {...common} rows={3} /> : <input {...common} type="text" />}
      {list && tags(value).length > 0 ? (
        <Tags text={value} id={`${id}h`} />
      ) : (
        <span className="sub" id={`${id}h`}>
          {hint}
        </span>
      )}
    </div>
  );
}
