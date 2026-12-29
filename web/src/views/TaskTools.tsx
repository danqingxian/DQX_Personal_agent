import { Fragment, useEffect, useId, useRef, useState } from "react";
import type {
  Appended,
  CardOption,
  Change,
  Destinations,
  FileFormat,
  Handoff,
  Kind,
  Method,
  Picked,
  Postcard,
  Recipe,
  RowLinks,
  Section,
  Source,
  SpaceSource,
  Task,
  TaskAction,
  TaskMore,
  ToolAction,
} from "../api/pages";
import { Rejected } from "../api/errors";
import { Icon } from "../components/Icon";
import { formatTime } from "../state/describe";
import type { Store } from "../state/store";
import { explain } from "../state/tasks";
import type { Go } from "./Shell";
import "../styles/tasktools.css";

export type Act = (action: TaskAction | ToolAction) => Promise<boolean>;
export type Tool = "split" | "file" | "card" | "pick" | "book" | "method" | "clock";
interface ToolProps {
  store: Store;
  task: Task;
  act: Act;
  go: Go;
}

const BUSY = new Set<Task["status"]>(["queued", "reading", "writing"]);
const MENU: { id: Tool; name: string; line: string; icon: string }[] = [
  { id: "split", name: "一起算", line: "谁该给谁多少，结清一笔勾一笔", icon: "check" },
  { id: "file", name: "存成文件", line: "日历、邮件草稿或表格，先看预览再存", icon: "file" },
  { id: "card", name: "做一页给别人看", line: "只带你勾的内容，存成一个网页文件", icon: "mail" },
  { id: "pick", name: "贴回对方的选择", line: "对方在那一页上选好了，照着换", icon: "hand" },
  { id: "book", name: "写进我的记录", line: "挑一条，加到行程或习惯里", icon: "book" },
  { id: "method", name: "存成做法", line: "下次办类似的事，照这样来", icon: "sparkle" },
];
const NAMES: Record<Tool, string> = { ...Object.fromEntries(MENU.map((m) => [m.id, m.name])), clock: "定时来看" } as Record<Tool, string>;

/** The page view carries more than Task declares; these fields exist only on some pages. */
export const more = (task: Task) => task as Task & TaskMore;
const enc = encodeURIComponent;
const chars = (text: string) => [...text].length;
const letter = (i: number) => String.fromCharCode(65 + (i % 26));

/** What the 更多 menu offers on this page. */
export function toolsFor(task: Task): Tool[] {
  const has = {
    split: Boolean(more(task).split),
    pick: task.sections.some((s) => s.kind === "choice"),
    book: task.sources.some((s) => s.type === "space"),
  };
  return MENU.map((m) => m.id).filter((id) => !(id in has) || has[id as keyof typeof has]);
}

export function ToolsMenu({ tools, onOpen }: { tools: Tool[]; onOpen: (tool: Tool) => void }) {
  const [shown, setShown] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!shown) return;
    const away = (e: PointerEvent) => {
      if (!box.current?.contains(e.target as Node)) setShown(false);
    };
    document.addEventListener("pointerdown", away);
    return () => document.removeEventListener("pointerdown", away);
  }, [shown]);
  return (
    <div className="tools-more" ref={box} onKeyDown={(e) => e.key === "Escape" && setShown(false)}>
      <button className="btn btn-quiet" aria-expanded={shown} onClick={() => setShown(!shown)}>
        更多 <Icon name="chevron" size={16} className="tools-caret" />
      </button>
      {shown && (
        <ul className="plain tools-menu">
          {MENU.filter((m) => tools.includes(m.id)).map((m) => (
            <li key={m.id}>
              <button
                onClick={() => {
                  setShown(false);
                  onOpen(m.id);
                }}
              >
                <Icon name={m.icon} />
                <span>
                  <strong>{m.name}</strong>
                  <span className="sub">{m.line}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** One tool at a time, between the page's head and its sections. */
export function ToolPanel({ tool, close, ...props }: ToolProps & { tool: Tool; close: () => void }) {
  return (
    <section className="part tool-panel" aria-label={NAMES[tool]}>
      <div className="section-head">
        <h2>{NAMES[tool]}</h2>
        <button className="icon-btn" aria-label={`收起「${NAMES[tool]}」`} onClick={close}>
          <Icon name="x" />
        </button>
      </div>
      {tool === "split" && <SplitTool {...props} />}
      {tool === "file" && <FileTool {...props} />}
      {tool === "card" && <CardTool {...props} />}
      {tool === "pick" && <PickTool {...props} />}
      {tool === "book" && <BookTool {...props} />}
      {tool === "method" && <MethodTool {...props} />}
      {tool === "clock" && <ClockTool {...props} />}
    </section>
  );
}

/* ---- files -------------------------------------------------------------------------------- */

function download(name: string, data: BlobPart, type: string): void {
  const url = URL.createObjectURL(new Blob([data], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.rel = "noopener";
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4_000);
}

export function fromBase64(text: string): Uint8Array<ArrayBuffer> {
  return Uint8Array.from(atob(text), (c) => c.charCodeAt(0));
}

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

/** Keeps one request id while the body stays the same, so a retry is answered once. */
function useRequestId(): (body: unknown) => string {
  const last = useRef<{ key: string; id: string } | null>(null);
  return (body) => {
    const key = JSON.stringify(body);
    if (last.current?.key !== key) last.current = { key, id: crypto.randomUUID() };
    return last.current.id;
  };
}

/* ---- words the owner keeps to themself ---------------------------------------------------- */

export interface Spot {
  where: string;
  text: string;
}
const INVISIBLE = /[\s\u00ad\u180e\u200b-\u200f\u2060-\u2064\ufeff]/gu;

/** Full-width and half-width, upper and lower case, and hidden marks all compare equal. */
export function fold(text: string): string {
  return text.normalize("NFKC").toLowerCase().replace(INVISIBLE, "");
}

/** "生日，花束 惊喜" is three words; a repeat is kept once. */
export function secretWords(raw: string): string[] {
  const seen = new Set<string>();
  return raw
    .split(/[\s,，、;；]+/u)
    .map((w) => w.trim())
    .filter((w) => {
      const key = fold(w);
      if (!key || seen.has(key)) return false;
      seen.add(key);
      return true;
    });
}

/** Only the literal words: a paraphrase slips through, so the owner still reads it all. */
export function findWords(spots: Spot[], words: string[]): { where: string; word: string }[] {
  return spots.flatMap((s) => {
    const hay = fold(s.text);
    return words.filter((w) => hay.includes(fold(w))).map((word) => ({ where: s.where, word }));
  });
}

function WordCheck({ words, setWords, spots }: { words: string; setWords: (v: string) => void; spots: Spot[] }) {
  const id = useId();
  const list = secretWords(words);
  const found = findWords(spots, list);
  return (
    <div className="tool-step">
      <div className="form-field">
        <label htmlFor={id}>有不想让对方看到的事吗？</label>
        <input id={id} value={words} placeholder="写几个词，比如 生日，花束" autoComplete="off" spellCheck={false} onChange={(e) => setWords(e.target.value)} />
      </div>
      <p className="sub">在要给出去的每一句里找一遍。这些词只留在这个窗口，不发出去，也不存下。只按字面找，换个说法就找不到，最后还要你自己看一遍。</p>
      {list.length > 0 &&
        (found.length > 0 ? (
          <div className="card-state bad" role="status">
            找到 {found.length} 处，改掉之前不能存：
            <ul>
              {found.map((f, i) => (
                <li key={i}>
                  {f.where}：{f.word}
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <p className="card-state" role="status">
            没找到这 {list.length} 个词。
          </p>
        ))}
    </div>
  );
}

/* ---- title and summary -------------------------------------------------------------------- */

export function IntroForm({ task, act, close }: { task: Task; act: Act; close: () => void }) {
  const locks = more(task).intro;
  const [title, setTitle] = useState(task.title);
  const [summary, setSummary] = useState(task.summary);
  // Whatever the owner rewrites is kept from then on, unless they untick it.
  const [keepTitle, setKeepTitle] = useState<boolean | null>(null);
  const [keepSummary, setKeepSummary] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const t = title.trim();
  const s = summary.trim();
  const lockTitle = keepTitle ?? (Boolean(locks?.lockTitle) || t !== task.title.trim());
  const lockSummary = keepSummary ?? (Boolean(locks?.lockSummary) || s !== task.summary.trim());
  const ok = t.length > 0 && chars(t) <= 80 && chars(s) <= 800;
  const save = async () => {
    setBusy(true);
    const done = await act({ action: "intro", title: t, summary: s, lockTitle, lockSummary });
    setBusy(false);
    if (done) close();
  };
  return (
    <form
      className="intro-form"
      aria-label="改标题和摘要"
      onSubmit={(e) => {
        e.preventDefault();
        if (ok && !busy) void save();
      }}
      onKeyDown={(e) => e.key === "Escape" && close()}
    >
      <label className="form-field">
        <span>标题</span>
        <input value={title} maxLength={80} required autoFocus onChange={(e) => setTitle(e.target.value)} />
      </label>
      <label className="form-field">
        <span>摘要</span>
        <textarea rows={3} value={summary} maxLength={800} onChange={(e) => setSummary(e.target.value)} />
      </label>
      <label className="check-line">
        <input type="checkbox" checked={lockTitle} onChange={(e) => setKeepTitle(e.target.checked)} />
        标题用我的，DQX 以后不改
      </label>
      <label className="check-line">
        <input type="checkbox" checked={lockSummary} onChange={(e) => setKeepSummary(e.target.checked)} />
        摘要用我的，DQX 以后不改
      </label>
      <div className="card-actions">
        <button className="btn btn-primary" disabled={!ok || busy}>
          {busy ? "正在存…" : "存下"}
        </button>
        <button type="button" className="btn btn-quiet" onClick={close}>
          算了
        </button>
      </div>
    </form>
  );
}

export function IntroNote({ task }: { task: Task }) {
  const locks = more(task).intro;
  if (!locks?.lockTitle && !locks?.lockSummary) return null;
  const what = locks.lockTitle && locks.lockSummary ? "标题和摘要" : locks.lockTitle ? "标题" : "摘要";
  return (
    <p className="sub intro-note">
      <Icon name="lock" size={14} /> {what}是你写的，DQX 以后不会改。
    </p>
  );
}

/* ---- a letter to check before it goes out ------------------------------------------------- */

/** The check holds for this exact letter: any change to its wording or its warnings asks again. */
export function draftStamp(section: Section): string {
  return JSON.stringify([section.id, section.rows.map((r) => [r.id, r.label, r.text]), section.attention ?? []]);
}

const rewriteText = (s: Section) =>
  `请按当前已选项重写这封信「${s.title}」。只改这一段。收信方、名称、日期和细节都要和现在选中的一致。材料里找不到的“已联系”“已预订”这类话请删掉，改成询问。`;

export function DraftCheck({ section, checked, onCheck, act, locked }: { section: Section; checked: boolean; onCheck: (on: boolean) => void; act: Act; locked: boolean }) {
  const [asked, setAsked] = useState<"" | "ok" | "fail">("");
  const rewrite = async () => setAsked((await act({ action: "refine", text: rewriteText(section) })) ? "ok" : "fail");
  return (
    <div className="draft-check" role="group" aria-label="发出去之前">
      <strong>{checked ? "你已经核对过这封信" : "发出去之前，先看一遍"}</strong>
      <ul>
        {(section.attention ?? []).map((a) => (
          <li key={a}>{a}</li>
        ))}
      </ul>
      <div className="draft-check-do">
        {!locked && (
          <button className="btn btn-soft" onClick={() => void rewrite()}>
            按现在的选择重写
          </button>
        )}
        <label className="check-line">
          <input type="checkbox" checked={checked} onChange={(e) => onCheck(e.target.checked)} />
          我逐句看过了，收信方和内容都对
        </label>
      </div>
      <p className="sub" aria-live="polite">
        {asked === "ok" ? "已交给 DQX。新的一版出来后，再核对一次。" : asked === "fail" ? "没交出去，可以再点一次。" : "核对过才能复制。重写只改这一段，不会替你发出。"}
      </p>
    </div>
  );
}

/* ---- save as a file: calendar, mail draft, spreadsheet ------------------------------------ */

const FORMATS: { id: FileFormat; name: string; hint: string; care: string }[] = [
  { id: "ics", name: "日历", hint: ".ics，一件事", care: "日历可能会共享给别人。核对标题和每一行，只留愿意给人看的。" },
  { id: "eml", name: "邮件草稿", hint: ".eml，不会寄出", care: "收件人会看到标题和下面的正文。核对地址、措辞，以及哪些能发出去。" },
  { id: "xlsx", name: "表格", hint: ".xlsx，两列", care: "勾的文字存成两列。先删掉不需要的姓名、留言和私人信息。" },
];
const ROWS_MAX = 36;
const EMAIL = /^[^\s@<>(),;:"[\]\\]+@[^\s@<>(),;:"[\]\\.]+(\.[^\s@<>(),;:"[\]\\.]+)+$/;

function localZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function zoneList(): string[] {
  try {
    return Intl.supportedValuesOf("timeZone");
  } catch {
    return [];
  }
}

function FileTool({ store, task }: ToolProps) {
  const zid = useId();
  const [format, setFormat] = useState<FileFormat>("ics");
  const [picked, setPicked] = useState<string[]>([]);
  const [own, setOwn] = useState<Record<string, { label: string; text: string }>>({});
  const [editing, setEditing] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const [when, setWhen] = useState<CalendarEntry>(emptyEntry);
  const [filledFrom, setFilledFrom] = useState("");
  const [to, setTo] = useState("");
  const [query, setQuery] = useState("");
  const [made, setMade] = useState<{ stamp: string; file: Handoff } | null>(null);
  const [waiting, setWaiting] = useState(false);
  const [failed, setFailed] = useState<{ stamp: string; text: string } | null>(null);
  const [checked, setChecked] = useState("");
  const [words, setWords] = useState("");
  const [saved, setSaved] = useState("");
  const [zones] = useState(zoneList);
  const [local] = useState(localZone);

  const lines = task.sections.flatMap((s) => s.rows.map((r) => ({ ...r, sid: s.id })));
  const flagged = new Map(task.sections.filter((s) => s.kind === "draft" && s.attention?.length).map((s) => [s.id, { title: s.title, reasons: s.attention ?? [] }]));
  const chosen = lines.filter((l) => picked.includes(l.id));
  const rows = chosen.map((l) => ({ id: l.id, ...(own[l.id] ?? { label: l.label, text: l.text }) }));
  const t = title.trim();
  let problem = "";
  if (chosen.length === 0) problem = "先勾至少一行。";
  else if (!t) problem = "标题还空着。";
  else if (chars(t) > 120) problem = "标题最多 120 个字。";
  else if (rows.some((r) => !(r.label.trim() || r.text.trim()) || chars(r.label) > 120 || chars(r.text) > 4000)) problem = "有一行空了，或者太长。";
  else if (format === "ics") problem = calendarProblem(when);
  else if (format === "eml" && to.trim() && !EMAIL.test(to.trim())) problem = "收件人只能写一个邮箱地址，也可以空着。";

  const body = {
    revision: task.revision,
    format,
    title: t,
    rows: rows.map((r) => ({ id: r.id, label: r.label.trim(), text: r.text.trim() })),
    ...(format === "ics" ? { start: `${when.day}T${when.from}`, end: `${when.endDay}T${when.until}`, timezone: when.zone.trim() } : {}),
    ...(format === "eml" ? { to: to.trim() } : {}),
  };
  // A preview, the check and the download all belong to this exact body on this version of the page.
  const stamp = JSON.stringify([task.id, body]);
  const file = !problem && made?.stamp === stamp ? made.file : null;
  const risky = [...new Set(chosen.map((l) => l.sid))].flatMap((sid) => flagged.get(sid) ?? []);
  const checkStamp = stamp + JSON.stringify(risky);
  const spots: Spot[] = file
    ? [{ where: "标题", text: file.preview.title }, ...(file.preview.to ? [{ where: "收件人", text: file.preview.to }] : []), ...file.preview.rows.map((r, i) => ({ where: `第 ${i + 1} 行`, text: `${r.label}\n${r.text}` }))]
    : [];
  const ready = file !== null && (risky.length === 0 || checked === checkStamp) && findWords(spots, secretWords(words)).length === 0;
  const name = file && /^DQX\.(ics|eml|xlsx)$/.test(file.filename) ? file.filename : `DQX.${format}`;

  const selection = JSON.stringify(rows);
  const suggestion = format === "ics" ? suggestCalendar(rows) : null;
  const same = suggestion && when.day === suggestion.day && when.from === suggestion.from && when.endDay === suggestion.endDay && when.until === suggestion.until;
  const q = fold(query);
  const full = chosen.length >= ROWS_MAX;

  const toggle = (id: string) => {
    setPicked((now) => (now.includes(id) ? now.filter((x) => x !== id) : [...now, id]));
    if (editing === id) setEditing(null);
  };
  const reword = (id: string, patch: Partial<{ label: string; text: string }>) => {
    const base = lines.find((l) => l.id === id);
    setOwn((o) => ({ ...o, [id]: { label: base?.label ?? "", text: base?.text ?? "", ...o[id], ...patch } }));
  };
  const look = async () => {
    setWaiting(true);
    setFailed(null);
    try {
      setMade({ stamp, file: await store.call<Handoff>("POST", `/pages/${enc(task.id)}/handoff`, body) });
    } catch (error) {
      setFailed({ stamp, text: explain(error) });
    } finally {
      setWaiting(false);
    }
  };

  return (
    <div className="tool-body">
      <p className="sub">挑几行，做成一个文件存到这台设备。没勾的行不会带上。导入日历、寄出邮件、打开表格，都由你自己来。</p>
      <div className="tool-step">
        <h3>做成什么</h3>
        <div className="seg">
          {FORMATS.map((f) => (
            <button key={f.id} aria-pressed={format === f.id} onClick={() => setFormat(f.id)}>
              {f.name} <span className="sub tool-inline">{f.hint}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="tool-step">
        <h3>
          带哪几行{" "}
          <span className="sub tool-inline" aria-live="polite">
            {chosen.length}/{Math.min(ROWS_MAX, lines.length)}
          </span>
        </h3>
        {lines.length > 8 && <input className="card-note" aria-label="找一行" placeholder="找一行，比如 晚上" value={query} onChange={(e) => setQuery(e.target.value)} />}
        {task.sections.map((s) => {
          const shown = s.rows.filter((r) => !q || fold(`${r.label}${r.text}${s.title}`).includes(q));
          if (shown.length === 0) return null;
          return (
            <div key={s.id} className="tool-group">
              <p className="sub">{s.title}</p>
              {shown.map((r) => (
                <label key={r.id} className="tool-pick">
                  <input type="checkbox" checked={picked.includes(r.id)} disabled={!picked.includes(r.id) && full} onChange={() => toggle(r.id)} />
                  <span>
                    {r.label && <strong>{r.label} </strong>}
                    {r.text}
                    {flagged.has(s.id) && <span className="chip tool-care">要核对</span>}
                  </span>
                </label>
              ))}
            </div>
          );
        })}
      </div>

      {chosen.length > 0 && (
        <div className="tool-step">
          <h3>文件里写的字</h3>
          <p className="sub">{FORMATS.find((f) => f.id === format)?.care}</p>
          {suggestion && !same && (
            <p className="tool-note">
              <span>
                从这一行读到：{suggestion.title}，{suggestion.day} {suggestion.from} 到 {suggestion.endDay === suggestion.day ? "" : `${suggestion.endDay} `}
                {suggestion.until}
                {suggestion.zone ? `，${suggestion.zone}` : "，没写时区"}
              </span>
              <button
                className="btn btn-soft"
                onClick={() => {
                  setWhen({ ...suggestion, zone: suggestion.zone || when.zone });
                  if (!t) setTitle(suggestion.title);
                  setFilledFrom(selection);
                }}
              >
                填进去
              </button>
            </p>
          )}
          {format === "ics" && filledFrom && filledFrom !== selection && <p className="sub">勾的行或字变了，再核对一下时间。</p>}
          <label className="form-field">
            <span>标题</span>
            <input value={title} maxLength={120} placeholder="比如 周五晚上吃饭" onChange={(e) => setTitle(e.target.value)} />
          </label>
          <ol className="plain tool-rows">
            {chosen.map((l, i) => {
              const r = rows[i] ?? l;
              return (
                <li key={l.id}>
                  {editing === l.id ? (
                    <div className="line-form">
                      <input className="card-note" aria-label={`第 ${i + 1} 行的小标题`} placeholder="小标题，可以空着" maxLength={120} value={r.label} onChange={(e) => reword(l.id, { label: e.target.value })} />
                      <textarea className="card-note" aria-label={`第 ${i + 1} 行的正文`} rows={3} maxLength={4000} value={r.text} onChange={(e) => reword(l.id, { text: e.target.value })} />
                      <div className="card-actions">
                        <button className="btn btn-soft" onClick={() => setEditing(null)}>
                          好了
                        </button>
                        {own[l.id] && (
                          <button
                            className="btn btn-quiet"
                            onClick={() =>
                              setOwn((o) => {
                                const { [l.id]: _, ...rest } = o;
                                return rest;
                              })
                            }
                          >
                            改回原样
                          </button>
                        )}
                      </div>
                    </div>
                  ) : (
                    <div className="tool-row">
                      <span>
                        {r.label && <strong>{r.label} </strong>}
                        {r.text}
                        {own[l.id] && <span className="chip">改过</span>}
                      </span>
                      <button className="link-btn" onClick={() => setEditing(l.id)}>
                        改字
                      </button>
                      <button className="link-btn" onClick={() => toggle(l.id)}>
                        不带这行
                      </button>
                    </div>
                  )}
                </li>
              );
            })}
          </ol>
        </div>
      )}

      {chosen.length > 0 && format === "ics" && (
        <div className="tool-step">
          <h3>什么时候</h3>
          <div className="tool-when">
            <div className="form-field">
              <span>开始</span>
              <span className="tool-pair">
                <input type="date" aria-label="开始日期" value={when.day} onChange={(e) => setWhen({ ...when, day: e.target.value, endDay: when.endDay || e.target.value })} />
                <input type="time" aria-label="开始时间" value={when.from} onChange={(e) => setWhen({ ...when, from: e.target.value })} />
              </span>
            </div>
            <div className="form-field">
              <span>结束</span>
              <span className="tool-pair">
                <input type="date" aria-label="结束日期" value={when.endDay} min={when.day} onChange={(e) => setWhen({ ...when, endDay: e.target.value })} />
                <input type="time" aria-label="结束时间" value={when.until} onChange={(e) => setWhen({ ...when, until: e.target.value })} />
              </span>
            </div>
            <div className="form-field">
              <label htmlFor={zid}>时区</label>
              <input id={zid} value={when.zone} list={`${zid}-z`} placeholder="比如 Asia/Singapore" spellCheck={false} autoComplete="off" onChange={(e) => setWhen({ ...when, zone: e.target.value })} />
              <datalist id={`${zid}-z`}>
                {zones.map((z) => (
                  <option key={z} value={z} />
                ))}
              </datalist>
            </div>
          </div>
          {local && when.zone !== local && (
            <button className="link-btn tool-link" onClick={() => setWhen({ ...when, zone: local })}>
              用这台设备的时区 {local}
            </button>
          )}
          <p className="sub">按活动所在地选时区。换季调钟时不存在或重复的时间，会请你换一个。</p>
        </div>
      )}

      {chosen.length > 0 && format === "eml" && (
        <div className="tool-step">
          <h3>写给谁</h3>
          <label className="form-field">
            <span>收件人，可以空着</span>
            <input type="email" inputMode="email" autoComplete="off" value={to} placeholder="打开草稿后再填也行" aria-invalid={Boolean(to.trim()) && !EMAIL.test(to.trim())} onChange={(e) => setTo(e.target.value)} />
          </label>
          <p className="sub">只写进草稿文件，不会寄出。</p>
        </div>
      )}

      <div className="tool-step">
        <h3>先看一眼</h3>
        {problem && <p className="sub">{problem}</p>}
        <div>
          <button className="btn btn-soft" disabled={Boolean(problem) || waiting} onClick={() => void look()}>
            <Icon name="eye" /> {waiting ? "正在排版…" : file ? "再看一遍" : "做个预览"}
          </button>
        </div>
        {made && !file && !waiting && (
          <p className="sub" role="status">
            内容变了，或这一页有了新版本，上一份预览收起来了。
          </p>
        )}
        {failed?.stamp === stamp && (
          <p className="card-state bad" role="alert">
            {failed.text}
          </p>
        )}
        {file && <FilePreview file={file} />}
        {file?.notice && <p className="sub">{file.notice}</p>}
      </div>

      {file && (
        <div className="tool-step">
          <h3>存下来</h3>
          {risky.length > 0 && (
            <div className="draft-check">
              <strong>存之前先核对</strong>
              {risky.map((r) => (
                <div key={r.title}>
                  <p className="sub">{r.title}</p>
                  <ul>
                    {r.reasons.map((x) => (
                      <li key={x}>{x}</li>
                    ))}
                  </ul>
                </div>
              ))}
              <label className="check-line">
                <input type="checkbox" checked={checked === checkStamp} onChange={(e) => setChecked(e.target.checked ? checkStamp : "")} />
                {format === "eml" ? `我看过预览，收件人（${file.preview.to || "空着"}）和正文都对` : "我看过预览，内容都对"}
              </label>
            </div>
          )}
          <WordCheck words={words} setWords={setWords} spots={spots} />
          <div className="card-actions">
            <button
              className="btn btn-primary"
              disabled={!ready}
              onClick={() => {
                download(name, fromBase64(file.base64), file.mime || "application/octet-stream");
                setSaved(stamp);
              }}
            >
              <Icon name="file" /> {saved === stamp ? "再存一次" : `存下 ${name}`}
            </button>
          </div>
          {saved === stamp && (
            <p className="sub" role="status">
              已经开始下载 {name}，在下载列表里能找到。
            </p>
          )}
        </div>
      )}
    </div>
  );
}

const wall = (v = "") => v.replace("T", " ");
const utc = (v = "") => `${v.slice(0, 16).replace("T", " ")} UTC`;

function FilePreview({ file }: { file: Handoff }) {
  const v = file.preview;
  if (file.format === "xlsx") {
    return (
      <figure className="tool-preview" aria-label="表格预览">
        <div className="tool-scroll">
          <table className="tool-table">
            <caption>{v.title}</caption>
            <thead>
              <tr>
                <th scope="col">标题</th>
                <th scope="col">正文</th>
              </tr>
            </thead>
            <tbody>
              {v.rows.map((r, i) => (
                <tr key={i}>
                  <td>{r.label}</td>
                  <td>{r.text}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </figure>
    );
  }
  return (
    <figure className="tool-preview" aria-label={file.format === "ics" ? "日历预览" : "邮件预览"}>
      <dl className="tool-facts">
        {file.format === "eml" && (
          <>
            <dt>收件人</dt>
            <dd>{v.to || "空着，打开后自己填"}</dd>
          </>
        )}
        <dt>{file.format === "eml" ? "主题" : "标题"}</dt>
        <dd>{v.title}</dd>
        {file.format === "ics" && (
          <>
            <dt>时间</dt>
            <dd>
              {wall(v.start)} 到 {wall(v.end)}，{v.timezone}
            </dd>
          </>
        )}
      </dl>
      <pre className="field-pre">{v.body}</pre>
      {file.format === "eml" && <figcaption className="sub">这是一封草稿，不会自己寄出。</figcaption>}
      {v.start_utc && <figcaption className="sub">文件里记的是 {utc(v.start_utc)} 到 {utc(v.end_utc)}，日历会按你的时区显示。</figcaption>}
    </figure>
  );
}

/* ---- a page for someone else -------------------------------------------------------------- */

const TITLES = { choice: ["你会选哪一个？", "帮我挑一个", "听听你的"], plain: ["给你的一页", "想让你看看", "一点小安排"] };
const CARD_FILE = "给你的一页.dqx.html";

/** Rows the page itself says move with this choice. */
function linkedTo(task: Task, group: Section | undefined): Set<string> {
  const out = new Set<string>();
  if (!group) return out;
  for (const r of group.rows) for (const id of (r as typeof r & RowLinks).affects ?? []) out.add(id);
  for (const s of task.sections) for (const r of s.rows) if ((r as typeof r & RowLinks).dependsOn === group.id) out.add(r.id);
  return out;
}

function money(amount: number, unit = ""): string {
  return amount.toLocaleString("zh-CN", { maximumFractionDigits: 2 }) + (unit && ` ${unit}`);
}

/** Only the fields a recipient needs survive, whatever else the server sends. */
export function cleanCard(card: Postcard): Postcard {
  const s = (v: unknown) => (typeof v === "string" ? v : "");
  return {
    title: s(card.title),
    options: card.options.map((o) => ({
      label: s(o.label),
      text: s(o.text),
      tag: s(o.tag),
      reply: s(o.reply),
      lines: o.lines.map((l) => ({ label: s(l.label), text: s(l.text) })),
      ...(typeof o.amount === "number" && Number.isFinite(o.amount) ? { amount: o.amount, unit: s(o.unit) } : {}),
    })),
  };
}

/** Every piece of text the file holds, with where it sits, for the owner to read and to search. */
export function cardSpots(card: Postcard): Spot[] {
  const plain = card.options.length === 1 && !card.options[0]?.reply;
  const field = (where: string, text: string) => (text ? [{ where, text }] : []);
  return [
    { where: "标题", text: card.title },
    ...card.options.flatMap((o: CardOption, i) => {
      const who = plain ? "" : `${letter(i)} 选项的`;
      return [
        ...field(`${who}名字`, o.label),
        ...field(`${who}标签`, o.tag),
        ...field(`${who}金额`, o.amount === undefined ? "" : money(o.amount, o.unit)),
        ...field(`${who}说明`, o.text),
        ...o.lines.map((l, j) => ({ where: `${who}第 ${j + 1} 行`, text: [l.label, l.text].filter(Boolean).join("\n") })),
        ...field(`${who}回复`, o.reply),
      ];
    }),
  ];
}

/** A self-contained page: no network, no fonts, no colours of its own beyond the reader's system. */
export function cardHtml(card: Postcard): string {
  const data = JSON.stringify(cleanCard(card))
    .replace(/</g, "\\u003c")
    .replace(/>/g, "\\u003e")
    .replace(/&/g, "\\u0026")
    .replace(/\u2028/g, "\\u2028")
    .replace(/\u2029/g, "\\u2029");
  return CARD_TEMPLATE.replace("__DQX_JSON__", () => data);
}

function CardTool({ store, task }: ToolProps) {
  const choices = task.sections.filter((s) => s.kind === "choice");
  const others = task.sections.filter((s) => s.kind !== "choice" && s.rows.length > 0);
  const [group, setGroup] = useState<string | null>(choices.length === 0 ? "" : null);
  const [show, setShow] = useState({ tag: false, amount: false, text: false });
  const [picked, setPicked] = useState<string[]>([]);
  const [typed, setTyped] = useState<string | null>(null);
  const [made, setMade] = useState<{ key: string; card: Postcard } | null>(null);
  const [looking, setLooking] = useState(false);
  const [loading, setLoading] = useState(false);
  const [problem, setProblem] = useState("");
  const [words, setWords] = useState("");
  const [sure, setSure] = useState("");
  const [saved, setSaved] = useState("");

  const chosen = choices.find((s) => s.id === group);
  const valid = group === "" || chosen !== undefined;
  const title = (typed ?? (group ? TITLES.choice[0] : TITLES.plain[0]) ?? "").trim();
  const linked = linkedTo(task, chosen);
  const rows = others.flatMap((s) => s.rows.map((r) => r.id)).filter((id) => picked.includes(id));
  const input = { title, group: group ?? "", rows, showText: Boolean(chosen) && show.text, showTag: Boolean(chosen) && show.tag, showAmount: Boolean(chosen) && show.amount };
  const key = JSON.stringify([task.id, task.revision, input]);
  const fresh = made?.key === key;
  const busy = BUSY.has(task.status);
  const canMake = valid && chars(title) >= 1 && chars(title) <= 60 && (group !== "" || rows.length > 0) && !busy && !loading;

  const add = (ids: string[]) => setPicked((now) => [...now, ...ids.filter((id) => !now.includes(id))]);
  const drop = (ids: string[]) => setPicked((now) => now.filter((id) => !ids.includes(id)));
  const make = async () => {
    setLoading(true);
    setProblem("");
    try {
      const card = await store.call<Postcard>("POST", `/pages/${enc(task.id)}/postcard`, { ...input, revision: task.revision });
      setMade({ key, card });
      setLooking(true);
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setLoading(false);
    }
  };

  if (looking && made) {
    const card = cleanCard(made.card);
    const spots = cardSpots(card);
    const clear = findWords(spots, secretWords(words)).length === 0;
    // Any change to the page, the settings or the searched words asks for the confirmation again.
    const sureKey = `${key}\n${words}`;
    const confirmed = fresh && clear && sure === sureKey;
    return (
      <div className="tool-body">
        <div>
          <button className="btn btn-quiet tool-back" onClick={() => setLooking(false)}>
            回去改
          </button>
        </div>
        {!fresh && (
          <p className="card-state bad" role="alert">
            这一页刚更新过，或你改了设置。这一份已经旧了，回去重新做一份。
          </p>
        )}
        <figure className="tool-card">
          <iframe title="对方会看到的样子" sandbox="allow-scripts" srcDoc={cardHtml(card)} />
          <figcaption className="sub">可以点点看，这就是对方打开文件看到的样子。</figcaption>
        </figure>
        <div className="tool-step">
          <h3>文件里的全部文字</h3>
          <p className="sub">所有选项都写进同一个文件，对方都能看到。DQX 不替你判断什么算秘密，请逐条看一遍。</p>
          <dl className="tool-facts">
            {spots.map((s, i) => (
              <Fragment key={i}>
                <dt>{s.where}</dt>
                <dd>{s.text}</dd>
              </Fragment>
            ))}
          </dl>
        </div>
        <WordCheck words={words} setWords={setWords} spots={spots} />
        <label className="check-line">
          <input type="checkbox" checked={confirmed} disabled={!fresh || !clear} onChange={(e) => setSure(e.target.checked ? sureKey : "")} />
          {clear ? "我看过了，上面每一句都可以给对方看" : "先处理上面找到的词，才能勾"}
        </label>
        <div className="card-actions">
          <button
            className="btn btn-primary"
            disabled={!confirmed}
            onClick={() => {
              // Search the exact file once more right before it is written.
              if (findWords(cardSpots(card), secretWords(words)).length > 0) return;
              download(CARD_FILE, cardHtml(card), "text/html;charset=utf-8");
              setSaved(sureKey);
            }}
          >
            <Icon name="file" /> 存下 {CARD_FILE}
          </button>
        </div>
        {saved === sureKey && (
          <p className="sub" role="status">
            已经开始下载。用你习惯的方式亲手发给对方，DQX 不会替你发。对方不用装 DQX，双击就能打开。
          </p>
        )}
      </div>
    );
  }

  return (
    <div className="tool-body">
      <p className="sub">做一个网页文件，对方不用装 DQX，双击就能看。只带你下面勾的内容，不带资料、便签和这一页的标题。</p>
      <div className="tool-step">
        <h3>想请对方帮你定什么？</h3>
        <ul className="plain tool-choices">
          {choices.map((s) => (
            <li key={s.id}>
              <button aria-pressed={group === s.id} onClick={() => setGroup(s.id)}>
                <strong>{s.title}</strong>
                <span className="sub">{s.rows.map((r, i) => `${letter(i)} ${r.label || r.text.slice(0, 12)}`).join("，")}</span>
              </button>
            </li>
          ))}
          <li>
            <button aria-pressed={group === ""} onClick={() => setGroup("")}>
              <strong>不用选，只给对方看看</strong>
              <span className="sub">只带下面你亲手勾的几行</span>
            </button>
          </li>
        </ul>
        {chosen && (
          <div className="tool-also">
            <span className="sub">每个选项都写上名字，还写上：</span>
            {(["tag", "amount", "text"] as const).map((k) => (
              <label key={k} className="check-line">
                <input type="checkbox" checked={show[k]} onChange={(e) => setShow({ ...show, [k]: e.target.checked })} />
                {{ tag: "标签", amount: "金额", text: "说明" }[k]}
              </label>
            ))}
          </div>
        )}
      </div>

      {valid && (
        <div className="tool-step">
          <h3>还带上哪几行？</h3>
          <p className="sub">{group === "" ? "对方只会看到你勾的这几行。" : "可以一行不带。带上的行会跟着对方的选择一起变。"}草稿要一行一行自己勾。</p>
          {chosen && linked.size > 0 && (
            <div>
              <button className="btn btn-soft" onClick={() => add([...linked].filter((id) => others.some((s) => s.kind !== "draft" && s.rows.some((r) => r.id === id))))}>
                勾上跟着这个选择变的行
              </button>
            </div>
          )}
          {others.length === 0 && <p className="sub">这一页没有别的内容，只问选项也行。</p>}
          {others.map((s) => {
            const ids = s.rows.map((r) => r.id);
            const all = ids.every((id) => picked.includes(id));
            return (
              <div key={s.id} className="tool-group">
                <p className="sub tool-group-head">
                  {s.title}
                  {s.kind !== "draft" && (
                    <button className="link-btn" onClick={() => (all ? drop(ids) : add(ids))}>
                      {all ? "整节不带" : "整节带上"}
                    </button>
                  )}
                </p>
                {s.rows.map((r) => (
                  <label key={r.id} className="tool-pick">
                    <input type="checkbox" checked={picked.includes(r.id)} onChange={() => (picked.includes(r.id) ? drop([r.id]) : add([r.id]))} />
                    <span>
                      {r.label && <strong>{r.label} </strong>}
                      {r.text}
                      {linked.has(r.id) && <span className="chip">跟着变</span>}
                    </span>
                  </label>
                ))}
              </div>
            );
          })}
        </div>
      )}

      {valid && (
        <div className="tool-step">
          <h3>写在最上面的标题</h3>
          <input className="card-note" aria-label="标题" value={typed ?? title} maxLength={80} onChange={(e) => setTyped(e.target.value)} />
          <div className="tool-also">
            {(group ? TITLES.choice : TITLES.plain).map((t) => (
              <button key={t} className="btn btn-quiet" aria-pressed={title === t} onClick={() => setTyped(t)}>
                {t}
              </button>
            ))}
            <span className={`sub ${chars(title) > 60 ? "hint bad" : ""}`}>{chars(title)}/60</span>
          </div>
          <p className="sub">不会自动带上这一页的标题，写什么由你定。</p>
        </div>
      )}

      {busy && <p className="sub">DQX 正在改这一页，等它写完再做。</p>}
      {valid && group === "" && rows.length === 0 && <p className="sub">至少勾一行。</p>}
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
      <div className="card-actions">
        <button className="btn btn-primary" disabled={!canMake} onClick={() => void make()}>
          {loading ? "正在做…" : "做好，看看"}
        </button>
        {made && fresh && !loading && (
          <button className="btn btn-quiet" onClick={() => setLooking(true)}>
            看刚才那份
          </button>
        )}
      </div>
    </div>
  );
}

const CHANGE: Record<Change["kind"], string> = { added: "会加上", changed: "会换成", removed: "会去掉", conflict: "你改过，保留不动" };

/** The recipient copied a line such as「我选 B · …〔dqx-…〕」back to the owner. */
function PickTool({ store, task, act }: ToolProps) {
  const [text, setText] = useState("");
  const [found, setFound] = useState<{ pick: Picked; revision: number; text: string } | null>(null);
  const [loading, setLoading] = useState(false);
  const [applying, setApplying] = useState(false);
  const [problem, setProblem] = useState("");
  const [done, setDone] = useState("");
  const stale = found !== null && (found.revision !== task.revision || found.text !== text.trim());
  const pick = found?.pick;
  const kept = pick?.changes.filter((c) => c.kind === "conflict").length ?? 0;

  const look = async () => {
    const said = text.trim();
    setLoading(true);
    setProblem("");
    setDone("");
    setFound(null);
    try {
      const answer = await store.call<Picked>("POST", `/pages/${enc(task.id)}/pick`, { text: said, revision: task.revision });
      setFound({ pick: answer, revision: task.revision, text: said });
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setLoading(false);
    }
  };
  const apply = async (p: Picked) => {
    setApplying(true);
    const ok = await act({ action: "choose", row: p.row });
    setApplying(false);
    if (!ok) return;
    setDone(`换成了「${p.label}」。`);
    setFound(null);
    setText("");
  };

  return (
    <div className="tool-body">
      <div className="form-field">
        <label htmlFor="pick-text">把对方回你的那段贴进来</label>
        <textarea id="pick-text" rows={3} value={text} placeholder="一行「我选…」或整段都行" onChange={(e) => setText(e.target.value)} />
      </div>
      <p className="sub">贴进来只是先对照，不会改任何东西。</p>
      <div className="card-actions">
        <button className="btn btn-primary" disabled={!text.trim() || loading} onClick={() => void look()}>
          {loading ? "正在对照…" : "看看会改什么"}
        </button>
      </div>
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
      {done && (
        <p className="card-state" role="status">
          {done}
        </p>
      )}
      {pick && (
        <div className="tool-step" aria-live="polite">
          <h3>对方建议选「{pick.label}」</h3>
          <p className="sub">这只是对方的建议。DQX 不核对是谁发来的。</p>
          {stale ? (
            <p className="card-state bad">
              这一页在你对照之后更新了，或者贴的字变了。{" "}
              <button className="link-btn" onClick={() => void look()}>
                再对照一次
              </button>
            </p>
          ) : pick.selected ? (
            <p className="card-state">这一页现在就是这个选择，不用换。</p>
          ) : (
            <>
              {pick.changes.length === 0 ? (
                <p className="sub">没有别的行要跟着变。</p>
              ) : (
                <ul className="plain tool-changes">
                  {pick.changes.map((c, i) => (
                    <li key={`${i}:${c.id}`}>
                      <span className="sub">
                        {CHANGE[c.kind]} · {c.title}
                      </span>
                      {c.before && c.kind !== "added" && <s>{c.before}</s>}
                      {c.after && c.kind !== "removed" && <span>{c.after}</span>}
                    </li>
                  ))}
                </ul>
              )}
              {kept > 0 && <p className="sub">你亲手写过的 {kept} 处原样保留。</p>}
              <div className="card-actions">
                <button className="btn btn-primary" disabled={applying} onClick={() => void apply(pick)}>
                  {applying ? "正在换…" : `就按「${pick.label}」换`}
                </button>
                <button className="btn btn-quiet" onClick={() => setFound(null)}>
                  先不换
                </button>
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}

/* ---- settling shared expenses --------------------------------------------------------------- */

export function cents(n: number): string {
  const abs = Math.abs(n);
  return (n < 0 ? "-" : "") + (abs % 100 === 0 ? String(abs / 100) : (abs / 100).toFixed(2));
}

function SplitTool({ store, task, act }: ToolProps) {
  const split = more(task).split;
  const [pending, setPending] = useState("");
  const [asking, setAsking] = useState(false);
  const [saving, setSaving] = useState(false);
  const [problem, setProblem] = useState("");
  if (!split) return <p className="sub">这一页现在算不了账。资料变了的话，先重读资料。</p>;
  const { unit, cashier } = split;
  const rows = task.sections.flatMap((s) => s.rows);
  const owed = split.rows.filter((p) => p.name !== cashier && p.balance !== 0).map((p) => ({ p, row: rows.find((r) => r.id === p.task) }));
  const open = owed.filter((x) => !x.row?.done);
  const checkable = owed.filter((x) => x.row && !x.row.locked);
  const sum = (pick: (n: number) => number) => open.reduce((total, x) => total + pick(x.p.balance), 0);
  const toggle = async (id: string) => {
    setPending(id);
    await act({ action: "toggle", row: id });
    setPending("");
  };
  const excel = async () => {
    setSaving(true);
    setProblem("");
    try {
      const { base64 } = await store.call<{ base64: string }>("POST", `/pages/${enc(task.id)}/split`, { revision: task.revision });
      download("DQX-分账.xlsx", fromBase64(base64), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet");
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setSaving(false);
    }
  };
  return (
    <div className="tool-body">
      <p>
        共 {cents(split.total)} {unit}，按{split.basis}分摊，由 {cashier} 收退。
      </p>
      {split.warnings.length > 0 && (
        <div className="part-care tool-warn" role="alert">
          <ul>
            {split.warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
          </ul>
          {split.review?.length ? (
            asking ? (
              <p className="line-note">
                <span>已经逐笔查过 {split.review.join("、")} 的旧款，原表反映了实际转账？确认后按现在的表结算。</span>
                <button className="btn btn-soft" onClick={() => void act({ action: "reconcile" }).then(() => setAsking(false))}>
                  查清了，按现在的表算
                </button>
                <button className="btn btn-quiet" onClick={() => setAsking(false)}>
                  再看看
                </button>
              </p>
            ) : (
              <button className="btn btn-soft" onClick={() => setAsking(true)}>
                旧款已经查清
              </button>
            )
          ) : null}
        </div>
      )}
      <dl className="tool-tiles">
        <div>
          <dt>{cashier} 还要收</dt>
          <dd>
            {cents(sum((b) => Math.max(b, 0)))} <small>{unit}</small>
          </dd>
        </div>
        <div>
          <dt>{cashier} 还要退</dt>
          <dd>
            {cents(sum((b) => Math.max(-b, 0)))} <small>{unit}</small>
          </dd>
        </div>
        <div>
          <dt>核对了</dt>
          <dd>
            {checkable.filter((x) => x.row?.done).length} <small>/ {checkable.length} 笔</small>
          </dd>
        </div>
      </dl>
      {owed.length === 0 ? (
        <p className="sub">大家都结清了。</p>
      ) : (
        <ul className="plain">
          {owed.map(({ p, row }) => (
            <li key={p.name} className={`set ${row?.done ? "tool-done" : ""}`}>
              <span className="set-main">
                {p.balance > 0 ? `${p.name} 给 ${cashier}` : `${cashier} 退给 ${p.name}`}
                <span className="sub">
                  {cents(Math.abs(p.balance))} {unit}
                </span>
              </span>
              {row && !row.locked ? (
                <button className="btn btn-soft" aria-pressed={row.done} disabled={pending !== ""} onClick={() => void toggle(row.id)}>
                  {row.done && <Icon name="check" size={16} />}
                  {pending === row.id ? "正在记…" : row.done ? "已核对" : "核对"}
                </button>
              ) : (
                <span className="sub">{row?.locked ? "已手改，按原表" : "按原表"}</span>
              )}
            </li>
          ))}
        </ul>
      )}
      {open.length > 0 && <p className="sub">还没核对：{open.map((x) => x.p.name).join("、")}</p>}
      <p className="sub">真的结清了再勾。待收、待退和群通知会跟着扣掉。DQX 不会转账，也不会替你发消息。</p>
      <div className="card-actions">
        <button className="btn btn-soft" disabled={saving} onClick={() => void excel()}>
          <Icon name="file" /> {saving ? "正在准备…" : "下载分账明细 Excel"}
        </button>
      </div>
      <p className="sub">表里有所有人的名字、原表金额、核对记录和剩下的钱，不含手改的文字。</p>
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
      <details className="more">
        <summary>每个人怎么算</summary>
        <p className="sub">
          应摊 = {cents(split.total)} × 个人{split.basis} ÷ {split.sumWeight}。还差 = 应摊 − 垫付 − 预转。正数给 {cashier}，负数由 {cashier} 退。数据来自「{split.source}」，垫付列：{split.expenses.join("、") || "无"}，预转列：
          {split.payments.join("、") || "无"}。
        </p>
        <div className="tool-scroll" tabIndex={0} role="region" aria-label="每个人的明细">
          <table className="tool-table">
            <thead>
              <tr>
                {["名字", split.basis, "应摊", "垫付", "预转", "还差"].map((h) => (
                  <th key={h} scope="col">
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {split.rows.map((r) => (
                <tr key={r.name}>
                  <th scope="row">
                    {r.name}
                    {r.name === cashier && " · 收款"}
                  </th>
                  <td>{r.weight}</td>
                  <td>{cents(r.share)}</td>
                  <td>{cents(r.paid)}</td>
                  <td>{cents(r.transfer)}</td>
                  <td>{r.name === cashier ? "—" : cents(r.balance)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="sub">单位：{unit}</p>
      </details>
    </div>
  );
}

/* ---- write into one of the owner's records ------------------------------------------------ */

const HABIT_MAX = 70;
const oneLine = (s: string) => s.replace(/\s+/g, " ").trim();

/** A habit is one line: the title and the body joined, at most 70 characters. */
export function habitLine(title: string, body: string | null): string {
  return [...[oneLine(title), oneLine(body ?? "")].filter(Boolean).join(" · ")].slice(0, HABIT_MAX).join("");
}

function BookTool({ store, task, go }: ToolProps) {
  const books = task.sources.filter((s) => s.type === "space") as (Source & SpaceSource)[];
  const [sid, setSid] = useState(books.length === 1 ? (books[0]?.id ?? "") : "");
  const [tick, setTick] = useState(0);
  const [loaded, setLoaded] = useState<{ key: string; dest?: Destinations; error?: string } | null>(null);
  const [tid, setTid] = useState("");
  const [rowId, setRowId] = useState("");
  const [label, setLabel] = useState("");
  const [body, setBody] = useState<string | null>(null);
  const [step, setStep] = useState<"edit" | "review">("edit");
  const [sending, setSending] = useState(false);
  const [fail, setFail] = useState<{ text: string; conflict: boolean } | null>(null);
  const [saved, setSaved] = useState<Appended | null>(null);
  const requestId = useRequestId();
  const book = books.find((b) => b.id === sid);
  const key = `${sid}:${tick}`;

  useEffect(() => {
    if (!sid) return;
    let alive = true;
    store.call<Destinations>("GET", `/pages/${enc(task.id)}/destinations/${enc(sid)}`).then(
      (dest) => alive && setLoaded({ key: `${sid}:${tick}`, dest }),
      (error: unknown) => alive && setLoaded({ key: `${sid}:${tick}`, error: explain(error) }),
    );
    return () => {
      alive = false;
    };
  }, [store, task.id, sid, tick]);

  const restart = () => {
    setTid("");
    setRowId("");
    setLabel("");
    setBody(null);
    setStep("edit");
    setFail(null);
    setSaved(null);
  };
  const open = book?.instance ? (
    <button className="btn btn-soft" onClick={() => go({ page: "records", id: book.instance ?? "" })}>
      打开「{book.name}」
    </button>
  ) : null;

  if (books.length === 0) return <p className="sub">这件事没带你的记录。先在资料里加一本，再回来写。</p>;
  if (!book) {
    return (
      <div className="tool-body">
        <h3>写进哪一本</h3>
        <ul className="plain">
          {books.map((b) => (
            <li key={b.id}>
              <button
                className="btn btn-quiet"
                onClick={() => {
                  restart();
                  setSid(b.id);
                }}
              >
                <Icon name="book" /> {b.name}
              </button>
            </li>
          ))}
        </ul>
      </div>
    );
  }
  const back =
    books.length > 1 ? (
      <button
        className="btn btn-quiet tool-back"
        onClick={() => {
          restart();
          setSid("");
        }}
      >
        换一本
      </button>
    ) : null;
  const current = loaded?.key === key ? loaded : null;
  const past = current?.dest?.history ?? [];
  const history =
    past.length > 0 ? (
      <details className="more">
        <summary>之前写进去的 {past.length} 条</summary>
        <ul className="plain">
          {past.slice(0, 6).map((h) => (
            <li key={`${h.version}-${h.at}`} className="sub">
              {h.title} · {h.label} · {formatTime(h.at)}
            </li>
          ))}
        </ul>
      </details>
    ) : null;

  // Shown before anything that depends on the re-read, so a slow or failed refresh never hides a write that went through.
  if (saved) {
    return (
      <div className="tool-body">
        <div className="card-state" role="status">
          已写进 {saved.title}：{saved.label}
          {saved.text && <span className="sub">{saved.text}</span>}
        </div>
        <p className="sub">只加了这一条。原来的记录和这一页都没变。</p>
        <div className="card-actions">
          {open}
          <button className="btn btn-quiet" onClick={restart}>
            再写一条
          </button>
        </div>
        {history}
      </div>
    );
  }
  if (!current) return <p className="sub" role="status">正在翻开「{book.name}」…</p>;
  if (!current.dest) {
    return (
      <div className="tool-body">
        {back}
        <p className="card-state bad" role="alert">
          {current.error}
        </p>
        <div>
          <button className="btn btn-soft" onClick={() => setTick(tick + 1)}>
            再试一次
          </button>
        </div>
      </div>
    );
  }
  const dest = current.dest;
  const habit = dest.kind === "habit-tracker";
  if (dest.kind === "money-desk") {
    return (
      <div className="tool-body">
        {back}
        <p className="sub">
          <Icon name="lock" size={14} /> 账本在这里只能看。DQX 不往里写金额，要记账请在「{book.name}」里自己记。
        </p>
        <div>{open}</div>
      </div>
    );
  }
  if (habit && book.row) {
    return (
      <div className="tool-body">
        {back}
        <p className="sub">你只给 DQX 看了这本习惯里的一条。要新加一个习惯，得把整本交给这件事。</p>
      </div>
    );
  }

  const targets = dest.targets;
  const target = targets.find((t) => t.id === tid) ?? (targets.length === 1 ? targets[0] : undefined);
  if (targets.length === 0) {
    return (
      <div className="tool-body">
        {back}
        <p className="sub">「{book.name}」里现在没有能写进去的地方。</p>
        <div>
          <button className="btn btn-soft" onClick={() => setTick(tick + 1)}>
            重新看看
          </button>
        </div>
      </div>
    );
  }
  const lines = task.sections.flatMap((s) => s.rows.map((r) => ({ section: s.title, row: r })));
  const row = lines.find((l) => l.row.id === rowId)?.row;
  const finalLabel = habit ? habitLine(label, body) : label.trim();
  const finalText = habit ? "" : (body ?? "").trim();
  const limit = habit ? HABIT_MAX : 120;
  const ready = Boolean(target && row && finalLabel) && chars(label.trim()) <= limit && (habit || chars(body ?? "") <= 4000);
  const place = target ? `${book.name} › ${target.title}` : book.name;

  const send = async () => {
    if (!target || !row) return;
    const payload = { revision: task.revision, source: book.id, target: target.id, version: dest.version, row: row.id, label: finalLabel, text: finalText };
    setSending(true);
    setFail(null);
    try {
      setSaved(await store.call<Appended>("POST", `/pages/${enc(task.id)}/append`, { request_id: requestId(payload), ...payload }));
      setTick(tick + 1);
    } catch (error) {
      // The same 409 comes back when this page or the record changed. Either way: read again, keep the words.
      const conflict = error instanceof Rejected && error.status === 409;
      setFail({ conflict, text: conflict ? `「${book.name}」或这一页刚在别处改过。刷新一下再写，你写的字都留着。` : explain(error) });
    } finally {
      setSending(false);
    }
  };

  const preview = (
    <div className="tool-preview">
      <p className="sub">
        写到 {place}
        {target?.hint && `。${target.hint}`}
      </p>
      <p>
        <strong>{finalLabel || (habit ? "还没写名称" : "还没写标题")}</strong>
      </p>
      {!habit && (finalText ? <p className="line-text">{finalText}</p> : <p className="sub">不带正文</p>)}
    </div>
  );

  if (step === "review") {
    return (
      <div className="tool-body">
        <h3>看一眼再写</h3>
        {preview}
        <ul className="sub">
          <li>只在「{target?.title}」里加这一条</li>
          <li>原来的记录不会被改，也不会被盖掉</li>
          <li>这一页保持原样</li>
          <li>开着跟着更新的话，这一条之后可能被一起读到</li>
          {habit && <li>会成为一个新习惯，不设提醒</li>}
        </ul>
        {fail && (
          <div className="card-state bad" role="alert">
            {fail.text}{" "}
            {fail.conflict && (
              <button
                className="link-btn"
                onClick={() => {
                  setFail(null);
                  setStep("edit");
                  setTick(tick + 1);
                }}
              >
                刷新后再看
              </button>
            )}
          </div>
        )}
        <div className="card-actions">
          <button className="btn btn-primary" disabled={sending || fail?.conflict === true} onClick={() => void send()}>
            {sending ? "正在写…" : fail ? "再试一次" : "确认，写进去"}
          </button>
          <button
            className="btn btn-quiet"
            disabled={sending}
            onClick={() => {
              setFail(null);
              setStep("edit");
            }}
          >
            回去改改
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="tool-body">
      {back}
      <p className="sub">从这一页挑一条，写进「{book.name}」。只写你留下的字。</p>
      {targets.length > 1 && (
        <div className="tool-step">
          <h3>{dest.kind === "travel-journal" ? "写到哪一天" : "写到哪里"}</h3>
          <div className="tool-also">
            {targets.map((t) => (
              <button key={t.id} className="btn btn-soft" aria-pressed={target?.id === t.id} onClick={() => setTid(t.id)}>
                {t.title}
              </button>
            ))}
          </div>
        </div>
      )}
      <div className="tool-step">
        <h3>挑一条</h3>
        {lines.map(({ section, row: r }) => (
          <label key={r.id} className="tool-pick">
            <input
              type="radio"
              name="book-row"
              checked={r.id === rowId}
              onChange={() => {
                setRowId(r.id);
                setLabel([...(r.label || r.text)].slice(0, limit).join(""));
                setBody(null);
              }}
            />
            <span>
              <span className="sub">{section}</span>
              {r.label && <strong>{r.label} </strong>}
              {r.text}
            </span>
          </label>
        ))}
      </div>
      {row && (
        <div className="tool-step">
          <h3>写哪些字</h3>
          <label className="form-field">
            <span>
              {habit ? "习惯名称" : "标题"} <span className="sub tool-inline">{chars(label.trim())}/{limit}</span>
            </span>
            <input value={label} maxLength={limit} onChange={(e) => setLabel(e.target.value)} />
          </label>
          {body === null ? (
            <div>
              <button className="btn btn-quiet" disabled={!row.text} onClick={() => setBody(row.text)}>
                <Icon name="plus" size={16} /> {row.text ? "也带上正文" : "这一条没有正文"}
              </button>
            </div>
          ) : (
            <>
              <label className="form-field">
                <span>
                  正文 <span className="sub tool-inline">{chars(body)}/4000</span>
                </span>
                <textarea rows={habit ? 2 : 5} value={body} onChange={(e) => setBody(e.target.value)} />
              </label>
              <div>
                <button className="btn btn-quiet" onClick={() => setBody(null)}>
                  不带正文
                </button>
              </div>
            </>
          )}
          {habit && <p className="sub">名称和正文会连成一行，最多 {HABIT_MAX} 字。</p>}
          {preview}
        </div>
      )}
      <div className="card-actions">
        <button className="btn btn-primary" disabled={!ready} onClick={() => setStep("review")}>
          下一步
        </button>
        {!target && <span className="sub">先选写到哪里</span>}
        {target && !row && <span className="sub">先挑一条</span>}
      </div>
      {history}
    </div>
  );
}

/* ---- the way of working ------------------------------------------------------------------- */

export const KIND_NAME: Record<Kind, string> = { choice: "备选", checklist: "清单", timeline: "时间线", draft: "草稿", note: "说明", table: "表格" };
const METHOD_MAX = { title: 60, rule: 600, when: 120, except: 120 } as const;
type MethodDraft = Record<keyof typeof METHOD_MAX, string>;
const NO_METHOD: MethodDraft = { title: "", rule: "", when: "", except: "" };

export function methodProblem(d: MethodDraft): string {
  if (!d.title.trim()) return "给这个做法起个名字。";
  if (!d.rule.trim()) return "写下具体怎么做。";
  if (!d.when.trim()) return "写下哪些时候用，下次才找得到它。";
  const long = (Object.keys(METHOD_MAX) as (keyof MethodDraft)[]).find((k) => chars(d[k].trim()) > METHOD_MAX[k]);
  return long ? `「${{ title: "名字", rule: "怎么做", when: "哪些时候用", except: "什么时候不用" }[long]}」最多 ${METHOD_MAX[long]} 字。` : "";
}

/** A file name the owner can read: no path characters, not too long. */
export function safeName(name: string): string {
  return name.replace(/[\\/:*?"<>|\s]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "做法";
}

const clip = (text: string, n: number) => {
  const t = [...text.replace(/\s+/g, " ").trim()];
  return t.length > n ? `${t.slice(0, n).join("")}…` : t.join("");
};

/** Saved methods, the ones in use first, then the newest. */
export function shelfOrder(list: Method[]): Method[] {
  return [...list].sort((a, b) => Number(b.active) - Number(a.active) || b.at - a.at);
}

function MethodTool({ store, task, go }: ToolProps) {
  const [draft, setDraft] = useState(NO_METHOD);
  const [editing, setEditing] = useState<Method | null>(null);
  const [from, setFrom] = useState("");
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState("");
  const [problem, setProblem] = useState("");
  const [shelf, setShelf] = useState<Method[] | null>(null);
  const [shelfError, setShelfError] = useState("");
  const [tick, setTick] = useState(0);
  const requestId = useRequestId();
  const wrong = methodProblem(draft);
  const edits = task.changes.filter((c) => c.kind === "changed" || c.kind === "added").slice(0, 4);

  useEffect(() => {
    let alive = true;
    store.call<Method[]>("GET", "/methods").then(
      (list) => {
        if (!alive) return;
        setShelf(list);
        setShelfError("");
      },
      (error: unknown) => alive && setShelfError(explain(error)),
    );
    return () => {
      alive = false;
    };
  }, [store, tick]);

  const keep = (saved: Method) => setShelf((list) => [saved, ...(list ?? []).filter((m) => m.id !== saved.id)]);
  const reset = () => {
    setEditing(null);
    setFrom("");
    setDraft(NO_METHOD);
  };
  const type = (k: keyof MethodDraft, v: string) => {
    setDraft({ ...draft, [k]: v });
    setSaid("");
    setProblem("");
  };
  // Start the rule from something the owner just changed by hand, in their own before-and-after.
  const startFrom = (c: Change) => {
    setFrom(c.id);
    if (draft.rule.trim()) return;
    const lead = c.before.trim() ? `像这次把「${clip(c.before, 30)}」改成「${clip(c.after, 30)}」那样，` : `像这次加上「${clip(c.after, 40)}」那样，`;
    setDraft({ ...draft, rule: lead, title: draft.title || clip(c.title, 24) });
  };
  const save = async () => {
    const body = {
      ...(editing ? { id: editing.id, version: editing.version } : {}),
      project: task.id,
      revision: task.revision,
      title: draft.title.trim(),
      rule: draft.rule.trim(),
      when: draft.when.trim(),
      ...(draft.except.trim() ? { except: draft.except.trim() } : {}),
    };
    setBusy(true);
    setProblem("");
    try {
      const saved = await store.call<Method>("POST", "/methods", { request_id: requestId(body), ...body });
      keep(saved);
      setSaid(editing ? `「${saved.title}」存成了第 ${saved.version} 版。` : `存好了「${saved.title}」。以后新任务写到这类事，会问你要不要带上。`);
      reset();
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setBusy(false);
    }
  };
  const stop = async (m: Method) => {
    const body = { id: m.id, version: m.version, active: false };
    setBusy(true);
    setProblem("");
    try {
      const saved = await store.call<Method>("POST", "/methods", { request_id: requestId(body), ...body });
      keep(saved);
      if (editing?.id === m.id) reset();
      setSaid(`「${saved.title}」停用了，新建任务时不再提起它。`);
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setBusy(false);
    }
  };
  const field = (k: keyof MethodDraft, label: string, hint: string, rows = 0) => (
    <label className="form-field">
      <span>
        {label} <span className="sub tool-inline">{chars(draft[k].trim())}/{METHOD_MAX[k]}</span>
      </span>
      {rows ? (
        <textarea rows={rows} value={draft[k]} placeholder={hint} onChange={(e) => type(k, e.target.value)} />
      ) : (
        <input value={draft[k]} placeholder={hint} onChange={(e) => type(k, e.target.value)} />
      )}
    </label>
  );
  const list = shelf ? shelfOrder(shelf) : null;
  return (
    <div className="tool-body">
      <div className="tool-step">
        <h3>{editing ? `改「${editing.title}」` : "下次也这么办"}</h3>
        <p className="sub">
          {editing ? "存下后算新的一版，这一页会成为它的新例子。" : "用你的话写下这件事是怎么办的。下次新建任务时写到相关的事，DQX 会问你要不要带上。只存这几行，不存这一页的内容。"}
        </p>
        {!editing && edits.length > 0 && (
          <div className="tool-group">
            <p className="sub">从刚才改过的地方写起</p>
            <ul className="plain tool-changes">
              {edits.map((c) => (
                <li key={c.id}>
                  <button className="tool-edit" aria-pressed={from === c.id} onClick={() => startFrom(c)}>
                    <span className="sub">{c.title}</span>
                    {c.before.trim() && <s>{clip(c.before, 42)}</s>}
                    <span>{clip(c.after, 42)}</span>
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {field("title", "名字", "比如 比报价先算总价")}
        {field("rule", "怎么做", "写成完整的一句话，带上理由。比如 把单价、折扣、运费和加急费都算进总价，再看哪家赶得上日子", 3)}
        {field("when", "哪些时候用", "用逗号隔开，比如 报价，比价，供应商")}
        {field("except", "什么时候不用，可以不填", "比如 只问一家的时候")}
        {problem && (
          <p className="card-state bad" role="alert">
            {problem}
          </p>
        )}
        {said && !problem && (
          <p className="card-state" role="status">
            {said}
          </p>
        )}
        <div className="card-actions">
          <button className="btn btn-primary" disabled={Boolean(wrong) || busy} onClick={() => void save()}>
            {busy ? "正在存…" : editing ? `存成第 ${editing.version + 1} 版` : "存成做法"}
          </button>
          {editing && (
            <button className="btn btn-quiet" disabled={busy} onClick={reset}>
              不改了
            </button>
          )}
          {wrong && (draft.title || draft.rule || draft.when) && <span className="sub">{wrong}</span>}
        </div>
      </div>

      <div className="tool-step">
        <h3>
          存过的做法 {list && <span className="sub tool-inline">{list.filter((m) => m.active).length} 条在用</span>}
        </h3>
        {shelfError && (
          <p className="card-state bad">
            {shelfError}{" "}
            <button className="link-btn" onClick={() => setTick(tick + 1)}>
              再读一次
            </button>
          </p>
        )}
        {!list && !shelfError && <p className="sub">正在读…</p>}
        {list?.length === 0 && <p className="sub">还没有。上面存下第一条后会出现在这里。</p>}
        {list && list.length > 0 && (
          <ul className="plain">
            {list.map((m) => (
              <SavedMethod
                key={m.id}
                method={m}
                here={m.project === task.id}
                busy={busy}
                onOpen={() => go({ page: "task", id: m.project })}
                onEdit={() => {
                  setEditing(m);
                  setFrom("");
                  setDraft({ title: m.title, rule: m.rule, when: m.when, except: m.except });
                  setSaid("");
                  setProblem("");
                }}
                onStop={() => void stop(m)}
              />
            ))}
          </ul>
        )}
      </div>
      <RecipeFile store={store} task={task} />
    </div>
  );
}

function SavedMethod({ method: m, here, busy, onOpen, onEdit, onStop }: { method: Method; here: boolean; busy: boolean; onOpen: () => void; onEdit: () => void; onStop: () => void }) {
  const [open, setOpen] = useState(false);
  const [asking, setAsking] = useState(false);
  return (
    <li className={`saved-method ${m.active ? "" : "off"}`}>
      <button className="saved-method-head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <strong>{m.title}</strong>
        <span className="sub">
          第 {m.version} 版 · {formatTime(m.at)}
          {m.active ? "" : " · 已停用"}
        </span>
      </button>
      {open && (
        <div className="saved-method-body">
          <p className="line-text">{m.rule}</p>
          <dl className="tool-facts">
            <dt>哪些时候用</dt>
            <dd>{m.when}</dd>
            <dt>什么时候不用</dt>
            <dd>{m.except.trim() || "没写"}</dd>
            {m.example.trim() && (
              <>
                <dt>当时的例子</dt>
                <dd>{m.example}</dd>
              </>
            )}
          </dl>
          <div className="card-actions">
            {here ? (
              <span className="sub">就是这一页</span>
            ) : (
              <button className="link-btn" onClick={onOpen}>
                看原来那一页
              </button>
            )}
            {m.active &&
              (asking ? (
                <>
                  <span className="sub">停用后，新建任务时不再提起它。</span>
                  <button className="btn btn-quiet" onClick={() => setAsking(false)}>
                    留着
                  </button>
                  <button
                    className="btn btn-soft"
                    disabled={busy}
                    onClick={() => {
                      setAsking(false);
                      onStop();
                    }}
                  >
                    停用
                  </button>
                </>
              ) : (
                <>
                  <button className="btn btn-soft" disabled={busy} onClick={onEdit}>
                    修改
                  </button>
                  <button className="btn btn-quiet" disabled={busy} onClick={() => setAsking(true)}>
                    停用
                  </button>
                </>
              ))}
          </div>
        </div>
      )}
    </li>
  );
}

function RecipeFile({ store, task }: { store: Store; task: Task }) {
  const [base, setBase] = useState<Recipe | null>(null);
  const [loading, setLoading] = useState(false);
  const [problem, setProblem] = useState("");
  const [name, setName] = useState<string | null>(null);
  const [steps, setSteps] = useState<string | null>(null);
  const [copied, setCopied] = useState("");
  const load = async () => {
    setLoading(true);
    setProblem("");
    try {
      setBase(await store.call<Recipe>("GET", `/pages/${enc(task.id)}/recipe`));
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setLoading(false);
    }
  };
  if (!base) {
    return (
      <div className="tool-step">
        <h3>做法文件</h3>
        <p className="sub">把这一页的版式和做法存成文件，下次自己用，或者给朋友照着开一页。只带结构和说明，不带资料、内容和你的任何信息。</p>
        {problem && (
          <p className="card-state bad" role="alert">
            {problem}
          </p>
        )}
        <div>
          <button className="btn btn-soft" disabled={loading} onClick={() => void load()}>
            {loading ? "正在整理…" : "做成文件"}
          </button>
        </div>
      </div>
    );
  }
  const recipe: Recipe = { format: "dqx-method-1", name: (name ?? base.name).trim().slice(0, 80), instructions: (steps ?? base.instructions).trim().slice(0, 2400), sections: base.sections };
  const json = JSON.stringify(recipe, null, 2);
  const file = `${safeName(recipe.name)}.dqx.json`;
  return (
    <div className="tool-step">
      <h3>做法文件</h3>
      <label className="form-field">
        <span>做法名</span>
        <input value={name ?? base.name} maxLength={80} onChange={(e) => setName(e.target.value)} />
      </label>
      <label className="form-field">
        <span>怎么做，可以不写</span>
        <textarea rows={4} value={steps ?? base.instructions} maxLength={2400} onChange={(e) => setSteps(e.target.value)} />
      </label>
      <p className="sub">别在这里写私人信息，它会原样存进文件。这一页有：{recipe.sections.map((k) => KIND_NAME[k]).join("、") || "无"}。</p>
      <details className="more">
        <summary>文件里写的：{file}</summary>
        <pre className="field-pre">{json}</pre>
      </details>
      <div className="card-actions">
        <button className="btn btn-primary" disabled={!recipe.name} onClick={() => download(file, `${json}\n`, "application/json")}>
          <Icon name="file" /> 存下文件
        </button>
        <button
          className="btn btn-soft"
          disabled={!recipe.name}
          onClick={() =>
            void copyText(json).then((ok) => {
              setCopied(ok ? "已复制" : "没复制成");
              setTimeout(() => setCopied(""), 2_000);
            })
          }
        >
          <Icon name="copy" /> {copied || "复制"}
        </button>
        {(name !== null || steps !== null) && (
          <button
            className="btn btn-quiet"
            onClick={() => {
              setName(null);
              setSteps(null);
            }}
          >
            改回默认
          </button>
        )}
      </div>
    </div>
  );
}

/* ---- come back at a set time -------------------------------------------------------------- */

const WEEK = "日一二三四五六";
const PRESETS = [
  { key: "daily", label: "每天", days: [0, 1, 2, 3, 4, 5, 6] },
  { key: "weekdays", label: "工作日", days: [1, 2, 3, 4, 5] },
  { key: "pick", label: "自己选", days: [] },
] as const;

/** 「每天」「工作日」「每周一、三」, the way the server names it. */
export function daysLabel(days: number[]): string {
  const d = [...new Set(days)].sort((a, b) => a - b);
  if (d.length === 7) return "每天";
  if (d.join() === "1,2,3,4,5") return "工作日";
  return `每周${d.map((n) => WEEK[n] ?? "").join("、")}`;
}

function validZone(zone: string): boolean {
  try {
    new Intl.DateTimeFormat("en", { timeZone: zone });
    return zone.trim() !== "";
  } catch {
    return false;
  }
}

/** Only on a page a helper team writes: at the set time its lead looks again, whether or not the sources changed. */
function ClockTool({ task, act }: ToolProps) {
  const team = more(task).team;
  const r = team?.routine;
  const custom = Boolean(r?.days?.length && r.time);
  const [editing, setEditing] = useState(!r);
  if (!team) return null;
  const busy = BUSY.has(task.status);
  return (
    <div className="tool-body">
      <p className="sub">不管资料变没变，到点就请 {team.name} 看一次，按你的要求决定要不要写新一版。没有新东西时不会重复写。</p>
      {r && !editing && (
        <div className="tool-step">
          <p>
            <strong>{custom ? `${daysLabel(r.days ?? [])} ${r.time}` : r.name || "助手自带的日程"}</strong>
            <span className="sub tool-inline"> · {r.timeZone}</span>
          </p>
          {r.prompt && <p className="line-text">{r.prompt}</p>}
          <p className="sub">{r.enabled ? (r.due ? `下一次 ${formatTime(r.due)}` : "开着，正在排下一次") : "关着，打开后按这个时间来"}</p>
          <div className="card-actions">
            <button className="btn btn-soft" aria-pressed={r.enabled} disabled={task.archived} onClick={() => void act({ action: "routine", enabled: !r.enabled })}>
              {r.enabled ? "开着，点一下关掉" : "打开"}
            </button>
            <button className="btn btn-quiet" disabled={busy || task.archived} onClick={() => setEditing(true)}>
              {custom ? "改时间和要求" : "换成自己的时间"}
            </button>
          </div>
        </div>
      )}
      {editing && (
        <CadenceForm
          initial={{ days: custom && r?.days ? r.days : [1], time: custom && r?.time ? r.time : "09:00", zone: r?.timeZone || localZone() || "UTC", prompt: custom ? (r?.prompt ?? "") : "" }}
          lead={team.name}
          replacing={r && !custom ? r.name || "助手自带" : ""}
          busy={busy}
          save={async (v) => {
            const ok = await act({ action: "cadence", days: v.days, time: v.time, timeZone: v.zone, prompt: v.prompt });
            if (ok) setEditing(false);
          }}
          {...(r ? { cancel: () => setEditing(false) } : {})}
        />
      )}
    </div>
  );
}

interface Cadence {
  days: number[];
  time: string;
  zone: string;
  prompt: string;
}

function CadenceForm({ initial, lead, replacing, busy, save, cancel }: { initial: Cadence; lead: string; replacing: string; busy: boolean; save: (v: Cadence) => Promise<void>; cancel?: () => void }) {
  const id = useId();
  const [days, setDays] = useState(initial.days);
  const [preset, setPreset] = useState<(typeof PRESETS)[number]["key"]>(() => PRESETS.find((p) => p.key !== "pick" && p.days.join() === [...initial.days].sort().join())?.key ?? "pick");
  const [time, setTime] = useState(initial.time);
  const [zone, setZone] = useState(initial.zone);
  const [prompt, setPrompt] = useState(initial.prompt);
  const [saving, setSaving] = useState(false);
  const text = prompt.trim();
  const zoneOk = validZone(zone.trim());
  const ready = days.length > 0 && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time) && zoneOk && text.length > 0 && chars(text) <= 600;
  const flip = (d: number) => {
    if (days.includes(d) && days.length === 1) return;
    setDays(days.includes(d) ? days.filter((x) => x !== d) : [...days, d].sort((a, b) => a - b));
  };
  return (
    <form
      className="tool-step"
      onSubmit={(e) => {
        e.preventDefault();
        if (!ready || saving) return;
        setSaving(true);
        void save({ days, time, zone: zone.trim(), prompt: text }).finally(() => setSaving(false));
      }}
    >
      <div className="form-field">
        <span>哪几天</span>
        <div className="seg">
          {PRESETS.map((p) => (
            <button
              key={p.key}
              type="button"
              aria-pressed={preset === p.key}
              onClick={() => {
                setPreset(p.key);
                if (p.key !== "pick") setDays([...p.days]);
              }}
            >
              {p.label}
            </button>
          ))}
        </div>
        {preset === "pick" && (
          <div className="tool-also" role="group" aria-label="星期几">
            {[1, 2, 3, 4, 5, 6, 0].map((d) => (
              <button key={d} type="button" className="btn btn-soft tool-day" aria-pressed={days.includes(d)} aria-label={`周${WEEK[d]}`} onClick={() => flip(d)}>
                {WEEK[d]}
              </button>
            ))}
          </div>
        )}
      </div>
      <div className="tool-when">
        <label className="form-field">
          <span>几点</span>
          <input type="time" value={time} required onChange={(e) => setTime(e.target.value)} />
        </label>
        <div className="form-field">
          <label htmlFor={`${id}-z`}>按哪里的时间</label>
          <input id={`${id}-z`} value={zone} spellCheck={false} autoComplete="off" aria-invalid={!zoneOk} onChange={(e) => setZone(e.target.value)} />
          {!zoneOk && <span className="hint bad">没找到这个地方，写成 Asia/Tokyo 这样</span>}
        </div>
      </div>
      <label className="form-field">
        <span>到点只看什么</span>
        <textarea rows={3} value={prompt} placeholder="比如：只看两家的报价有没有变。和上次一样就不用写新一版。" onChange={(e) => setPrompt(e.target.value)} />
      </label>
      <p className={`sub ${chars(text) > 600 ? "hint bad" : ""}`}>{text ? `${chars(text)}/600` : "写一句才能存"}</p>
      <p className="tool-note">
        <span>
          存下后：{days.length ? daysLabel(days) : "还没选日子"} {time}（{zoneOk ? zone.trim() : "地方待定"}），{lead} 来看一次这件事。
          {replacing && ` 会换掉原来的「${replacing}」日程，助手本身不变。`}
        </span>
      </p>
      {busy && <p className="sub">这一页正在整理，写完再存。</p>}
      <div className="card-actions">
        <button className="btn btn-primary" disabled={!ready || saving || busy}>
          {saving ? "正在存…" : "存下并打开"}
        </button>
        {cancel && (
          <button type="button" className="btn btn-quiet" disabled={saving} onClick={cancel}>
            先不改
          </button>
        )}
      </div>
    </form>
  );
}

/** What the clock button says about the schedule. */
export function clockLabel(task: Task): string {
  const r = more(task).team?.routine;
  if (!r?.enabled) return "定时来看";
  return r.days?.length && r.time ? `${daysLabel(r.days)} ${r.time}` : r.name || "定时来看";
}

/* ---- who sees which source ---------------------------------------------------------------- */

/** Set when the task started; the server keeps it, so here it is only shown. */
export function TeamScope({ task }: { task: Task }) {
  const team = more(task).team;
  if (!team || team.helpers.length === 0) return null;
  return (
    <div className="team-scope">
      <h3>分工</h3>
      <ul className="plain">
        <li className="sub">{team.name} 看全部资料。</li>
        {team.helpers.map((h) => {
          const seen = (team.scope[h] ?? []).flatMap((id) => task.sources.find((s) => s.id === id)?.name ?? []);
          return (
            <li key={h} className="sub">
              {h}
              {seen.length === 0 ? " 不看资料。" : seen.length === task.sources.length ? " 也看全部。" : ` 只看：${seen.join("、")}。`}
            </li>
          );
        })}
      </ul>
      <p className="sub">分工是开始这件事时定的。之后加的资料只给 {team.name}。</p>
    </div>
  );
}

/* ---- calendar wording ---------------------------------------------------------------------- */
// Deliberately narrow: suggests a time only from the selected wording, never guesses tomorrow, a year or a zone.

export interface CalendarEntry {
  title: string;
  day: string;
  from: string;
  endDay: string;
  until: string;
  zone: string;
}

export const emptyEntry: CalendarEntry = { title: "", day: "", from: "", endDay: "", until: "", zone: "" };
const ZONES = new Map([
  ["新加坡时间", "Asia/Singapore"],
  ["北京时间", "Asia/Shanghai"],
  ["中国标准时间", "Asia/Shanghai"],
  ["东京时间", "Asia/Tokyo"],
  ["大阪时间", "Asia/Tokyo"],
  ["日本时间", "Asia/Tokyo"],
  ["香港时间", "Asia/Hong_Kong"],
  ["台北时间", "Asia/Taipei"],
]);

function knownZone(zone: string): boolean {
  if (!/^(?:UTC|GMT|[A-Za-z]+(?:\/[A-Za-z0-9_+-]+){1,3})$/.test(zone)) return false;
  return validZone(zone);
}

function validDay(day: string, weekday?: string): boolean {
  if (!/^[1-9]\d{3}-\d\d-\d\d$/.test(day)) return false;
  const date = new Date(day + "T00:00:00Z");
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === day && (!weekday || WEEK[date.getUTCDay()] === weekday.replace("天", "日"));
}

function timeProblem({ day, endDay, from, until }: CalendarEntry): string {
  if (![day, endDay].every((d) => validDay(d)) || ![from, until].every((t) => /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(t))) return "请填写完整的开始和结束日期、时间。";
  if (endDay + until <= day + from) return "结束要晚于开始。";
  return "";
}

export function calendarProblem(entry: CalendarEntry): string {
  const problem = timeProblem(entry);
  if (problem) return problem;
  const zone = entry.zone.trim();
  if (!zone) return "请确认活动所在的时区。";
  if (!knownZone(zone)) return "请选择城市时区，例如 Asia/Singapore 或 UTC。";
  return "";
}

// Accept an imported event, labeled endpoints or one unambiguous span.
const projected = /^(?<day>\d{4}-\d\d-\d\d) (?<from>\d\d:\d\d):00 (?<zone>\S+) 至 (?<endDay>\d{4}-\d\d-\d\d) (?<until>\d\d:\d\d):00 \k<zone> (?<name>.+?)(?: · .*)?$/u;
const span = new RegExp(
  [
    /^(?:日期\s*[:：]\s*)?(?<day>\d{4}(?:-\d{1,2}-\d{1,2}|\/\d{1,2}\/\d{1,2}|年\d{1,2}月\d{1,2}日))(?!\d)/,
    /(?:\s*[（(]?(?:星期|周|礼拜)(?<week>[一二三四五六日天])[）)]?)?/,
    /[\s·，,;；]*(?:时间\s*[:：]\s*)?(?<from>\d{1,2}[:：]\d\d)\s*[-－–—~～至到]\s*(?<until>\d{1,2}[:：]\d\d)/,
    /(?:[\s·，,;；]*(?:时区\s*[:：]\s*)?(?<zone>.+))?$/,
  ]
    .map((part) => part.source)
    .join(""),
  "u",
);
const generic = /^(?:日历(?:条目|事件|安排)?|日程(?:安排)?|行程|时间|日期|活动|未命名日程)$/;
const uncertain = /取消|改[期为至到成]|备选|暂定|待定|待确认|延后|延期|推迟|候选|可能|预计|浮动时间|次日|跨天|通宵|全天|重复规则|CANCELLED|TENTATIVE/iu;

function suggestion(entry: CalendarEntry): CalendarEntry | null {
  const { title } = entry;
  if (!title || title.length > 120 || generic.test(title)) return null;
  if (/[\r\n]|\d[:：]\d|\d{4}[-/年]\d|(?:上午|下午|晚上|凌晨|中午)$/.test(title)) return null;
  // An absent zone stays blank; the owner picks it before the preview.
  if (timeProblem(entry) || (entry.zone !== "" && !knownZone(entry.zone))) return null;
  return entry;
}

function readZone(raw: string): string | null {
  const zone = raw.trim().replace(/^(?:（(.+)）|\((.+)\))$/u, "$1$2");
  const offset = /^(.+?)(?:[，, ]+|[（(])\s*(?:UTC|GMT)\s*\+\s*0?([89])(?::?00)?[）)]?$/iu.exec(zone);
  const label = (offset?.[1] ?? zone).trim().replace(/当地时间$/, "时间");
  const city = ZONES.get(label) ?? ZONES.get(label + "时间");
  if (offset && (!city || (city === "Asia/Tokyo" ? "9" : "8") !== offset[2])) return null;
  return city ?? zone;
}

function endpoints(label: string, text: string): CalendarEntry | null {
  const match =
    /^(?:标题\s*[:：]\s*(?<title>[^\r\n]+?)\s+)?开始(?:时间)?\s*[:：]\s*(?<day>\d{4}-\d\d-\d\d) (?<from>\d\d:\d\d)\s+结束(?:时间)?\s*[:：]\s*(?<endDay>\d{4}-\d\d-\d\d) (?<until>\d\d:\d\d)(?:\s+时区\s*[:：]\s*(?<zone>.+?))?(?:\s+(?:地点|地址|说明|备注)\s*[:：](?<notes>[\s\S]+))?$/u.exec(
      text,
    )?.groups;
  if (!match) return null;
  const { title = label, day = "", from = "", endDay = "", until = "", notes = "" } = match;
  if (/\d{4}[-/年]\d|\d[:：]\d\d|(?:标题|开始|结束|时区)\s*[:：]/.test(notes)) return null;
  const zone = readZone(match.zone ?? "");
  if (zone === null) return null;
  const dateLabel = /^(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:\s*[（(]周([一二三四五六日天])[）)])?$/u.exec(label);
  if (dateLabel && (!validDay(day, dateLabel[3]) || +day.slice(5, 7) !== Number(dateLabel[1]) || +day.slice(8) !== Number(dateLabel[2]))) return null;
  return suggestion({ title: title.trim(), day, from, endDay, until, zone });
}

export function suggestCalendar(rows: readonly { label: string; text: string }[]): CalendarEntry | null {
  const row = rows[0];
  if (rows.length !== 1 || !row || row.text.length > 4000 || row.label.length > 120) return null;
  const text = row.text.trim().replace(/(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日/g, "$1年$2月$3日");
  // A time can be firm while the venue still needs booking. Only that clause is exempt.
  const wording = text.replace(/(?:场地|场馆|球场|座位|餐厅|房间)(?:(?:尚未|还未|未)(?:预订|预定|订好)[，, ]*)?待确认/g, "");
  if (uncertain.test(row.label + "\n" + wording)) return null;
  if (/\d[:：]\d|\d{4}[-/年]\d/.test(row.label)) return null;

  if (/开始(?:时间)?\s*[:：]/u.test(text)) return endpoints(row.label.trim(), text);

  const native = projected.exec(text)?.groups;
  if (native) {
    const { day = "", from = "", endDay = "", until = "", zone = "", name = "" } = native;
    return suggestion({ title: name.trim(), day, from, endDay, until, zone });
  }

  // Notes can hold meet-up or travel times. Drop them only after an explicit time field, and refuse competing dates or spans.
  let source = text;
  if (/时间\s*[:：]/.test(source)) {
    const notes = source.search(/[\s·，,;；]+(?:地点|地址|备注|说明)\s*[:：]/u);
    if (notes >= 0 && /时间\s*[:：]/.test(source.slice(0, notes))) {
      if (/\d{4}[-/年]\d|\d[:：]\d\d\s*[-－–—~～至到]/.test(source.slice(notes))) return null;
      source = source.slice(0, notes).trim();
    }
  }
  const date = /(?:日期\s*[:：]\s*)?\d{4}[-/年]\d/u.exec(source);
  if (!date) return null;
  const heading = source.slice(0, date.index);
  if (heading && !/[\s·，,;；]$/u.test(heading)) return null;
  const title = heading
    ? heading
        .replace(/^标题\s*[:：]\s*/u, "")
        .trim()
        .replace(/[·，,;；]$/u, "")
        .trim()
    : row.label.trim();
  const fields = span.exec(source.slice(date.index))?.groups;
  if (!fields?.day || !fields.from || !fields.until) return null;
  const day = fields.day
    .replace(/日$/, "")
    .split(/[-/年月]/)
    .map((n) => n.padStart(2, "0"))
    .join("-");
  if (!validDay(day, fields.week)) return null;
  let zoneText = fields.zone ?? "";
  const context = /^([^，,。]+当地时间)[，,。](.+)$/u.exec(zoneText);
  if (context?.[1] && context[2]) {
    if (/\d{4}[-/年]\d|\d[:：]\d\d|UTC|GMT|时间|时区|(?:东京|北京|香港|日本|新加坡)当地/.test(context[2])) return null;
    zoneText = context[1];
  }
  const zone = readZone(zoneText);
  if (zone === null) return null;
  const clock = (s: string) => s.replace("：", ":").padStart(5, "0");
  return suggestion({ title, day, endDay: day, from: clock(fields.from), until: clock(fields.until), zone });
}

/* ---- the file a recipient opens ----------------------------------------------------------- */
// System colours only, so it reads well in the recipient's light or dark mode without carrying a palette.

const CARD_TEMPLATE = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>给你的一页</title>
<style>
body{margin:0;padding:40px 18px 56px;background:Canvas;color:CanvasText;font:17px/1.65 -apple-system,"PingFang SC","Noto Sans SC","Microsoft YaHei",system-ui,sans-serif}
main{max-width:560px;margin:0 auto}
h1{margin:0 0 6px;font-size:28px;line-height:1.35}
.quiet{color:GrayText;font-size:15px}
.opts{display:grid;gap:10px;margin:20px 0}
.opt{display:flex;gap:12px;align-items:baseline;width:100%;padding:14px 16px;text-align:left;font:inherit;color:inherit;background:Canvas;border:1.5px solid color-mix(in srgb,CanvasText 18%,transparent);border-radius:14px;cursor:pointer}
.opt[aria-checked=true]{border-color:CanvasText}
.opt b{flex:none;font-size:14px;color:GrayText}
.opt span{flex:1}
.opt small{display:block;color:GrayText;font-size:14px}
.said{white-space:pre-wrap}
ol{list-style:none;margin:16px 0 0;padding:0}
li{padding:12px 0;border-top:1px solid color-mix(in srgb,CanvasText 12%,transparent)}
li p{margin:2px 0 0;white-space:pre-wrap}
.reply{margin-top:28px;padding:16px;border-radius:14px;border:1.5px dashed color-mix(in srgb,CanvasText 28%,transparent)}
textarea{box-sizing:border-box;width:100%;margin-top:6px;padding:10px 12px;font:15px/1.5 ui-monospace,Menlo,monospace;color:inherit;background:Canvas;border:1px solid color-mix(in srgb,CanvasText 18%,transparent);border-radius:10px;resize:none}
.copy{margin-top:10px;min-height:44px;padding:0 20px;border:0;border-radius:10px;background:CanvasText;color:Canvas;font:inherit;font-weight:600;cursor:pointer}
.copy:disabled{opacity:.35;cursor:default}
</style>
</head>
<body>
<main>
<h1 id="title"></h1>
<p class="quiet" id="hint" hidden>点一个你喜欢的，下面会跟着变。</p>
<div class="opts" id="opts" role="radiogroup" aria-labelledby="title"></div>
<section id="pane" aria-live="polite"></section>
<section class="reply" id="reply" hidden>
<strong>把你的选择带回去</strong>
<p class="quiet">复制下面这段，自己发给对方。这一页不会替你发送任何东西。</p>
<textarea id="box" readonly rows="2" aria-label="你的选择" placeholder="选好之后，你的选择会出现在这里"></textarea>
<button type="button" class="copy" id="copy" disabled>复制我的选择</button>
<p class="quiet" id="status" role="status"></p>
</section>
<p class="quiet">这是一份离线的文件：不联网、不发信，存下后内容就固定了。</p>
</main>
<script type="application/json" id="data">__DQX_JSON__</script>
<script>
(function () {
  "use strict";
  function $(id) { return document.getElementById(id); }
  function str(v) { return typeof v === "string" ? v : ""; }
  function el(tag, text, cls) { var n = document.createElement(tag); if (text) n.textContent = text; if (cls) n.className = cls; return n; }
  var data = null;
  try { data = JSON.parse($("data").textContent); } catch (e) { data = null; }
  var options = (data && Array.isArray(data.options) ? data.options : []).map(function (o) {
    o = o && typeof o === "object" ? o : {};
    var amount = typeof o.amount === "number" && isFinite(o.amount) ? o.amount.toLocaleString() + (o.unit ? " " + str(o.unit) : "") : "";
    var lines = (Array.isArray(o.lines) ? o.lines : []).map(function (l) { l = l && typeof l === "object" ? l : {}; return { label: str(l.label), text: str(l.text) }; });
    return { label: str(o.label), text: str(o.text), tag: str(o.tag), reply: str(o.reply), amount: amount, lines: lines };
  });
  var title = str(data && data.title) || "给你的一页";
  $("title").textContent = title;
  document.title = title;
  var pane = $("pane");
  function show(o) {
    pane.textContent = "";
    if (o.text) pane.appendChild(el("p", o.text, "said"));
    var ol = el("ol");
    o.lines.forEach(function (l) {
      if (!l.label && !l.text) return;
      var li = el("li");
      if (l.label) li.appendChild(el("strong", l.label));
      if (l.text) li.appendChild(el("p", l.text));
      ol.appendChild(li);
    });
    if (ol.children.length) pane.appendChild(ol);
  }
  if (!options.some(function (o) { return o.reply; })) { if (options[0]) show(options[0]); return; }
  $("hint").hidden = false;
  $("reply").hidden = false;
  var box = $("box"), copy = $("copy"), status = $("status");
  var buttons = options.map(function (o, i) {
    var b = el("button", "", "opt");
    b.type = "button";
    b.setAttribute("role", "radio");
    b.setAttribute("aria-checked", "false");
    b.tabIndex = i === 0 ? 0 : -1;
    b.appendChild(el("b", String.fromCharCode(65 + (i % 26))));
    var name = el("span", o.label);
    if (o.tag) name.appendChild(el("small", o.tag));
    b.appendChild(name);
    if (o.amount) b.appendChild(el("strong", o.amount));
    b.addEventListener("click", function () { pick(i); });
    b.addEventListener("keydown", function (e) {
      var j = e.key === "ArrowDown" || e.key === "ArrowRight" ? (i + 1) % options.length : e.key === "ArrowUp" || e.key === "ArrowLeft" ? (i - 1 + options.length) % options.length : -1;
      if (j < 0) return;
      e.preventDefault();
      buttons[j].focus();
      pick(j);
    });
    $("opts").appendChild(b);
    return b;
  });
  function pick(i) {
    buttons.forEach(function (b, j) { b.setAttribute("aria-checked", String(j === i)); b.tabIndex = j === i ? 0 : -1; });
    show(options[i]);
    box.value = options[i].reply;
    copy.disabled = !options[i].reply;
    status.textContent = "";
  }
  function done(ok) {
    status.textContent = ok ? "已复制。现在由你自己发给对方。" : "没能自动复制，已经选中上面的文字，按 ⌘C 或 Ctrl+C。";
    if (!ok) { box.focus(); box.select(); }
  }
  copy.addEventListener("click", function () {
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(box.value).then(function () { done(true); }, function () { done(false); });
    else done(false);
  });
})();
</script>
</body>
</html>
`;
