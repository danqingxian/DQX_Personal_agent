import { useEffect, useMemo, useState } from "react";
import type { Change, Edition, Row, Section, Source, Task } from "../api/pages";
import { Attach } from "../components/Attach";
import { Composer } from "../components/Composer";
import { Icon } from "../components/Icon";
import { formatTime } from "../state/describe";
import { useTasks, type Store } from "../state/store";
import { explain, taskLine } from "../state/tasks";
import { Page } from "./Page";
import type { Go } from "./Shell";
import { clockLabel, DraftCheck, draftStamp, IntroForm, IntroNote, more, TeamScope, ToolPanel, toolsFor, ToolsMenu, type Act, type Tool } from "./TaskTools";

const BUSY = new Set<Task["status"]>(["queued", "reading", "writing"]);

/** A task's result: the owner picks, ticks and rewrites on the page itself. */
export function TaskPage({ store, id, go, onMenu }: { store: Store; id: string; go: Go; onMenu: () => void }) {
  const { list, loaded } = useTasks(store);
  const task = list.find((t) => t.id === id);
  const [saving, setSaving] = useState(false);
  const [problem, setProblem] = useState("");
  const [source, setSource] = useState<string | null>(null);
  const [tool, setTool] = useState<Tool | null>(null);
  const [naming, setNaming] = useState(false);
  const changes = useMemo(() => new Map((task?.changes ?? []).map((c) => [c.id, c])), [task?.changes]);
  const unread = task?.unread ?? false;
  useEffect(() => {
    // Looking at it is what makes it read.
    if (task && unread && !saving) void store.tasks.change(task, { action: "seen" });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per version
  }, [task?.edition, unread]);

  if (!task) {
    return (
      <Page store={store} label="任务" onMenu={onMenu}>
        <h1>{loaded ? "找不到这件任务" : "正在打开…"}</h1>
        {loaded && (
          <button className="btn btn-outline" onClick={() => go({ page: "tasks" })}>
            看全部任务
          </button>
        )}
      </Page>
    );
  }
  const act: Act = async (action) => {
    setSaving(true);
    const wrong = await store.tasks.change(task, action);
    setSaving(false);
    setProblem(wrong ?? "");
    return wrong === null;
  };
  const busy = BUSY.has(task.status);
  const line = taskLine(task);
  const locked = saving || task.archived;
  const editable = !task.archived && task.sections.length > 0;
  // Panels stay open while DQX writes, so nothing half-done is lost; each one checks the page's version itself.
  const tools = editable ? toolsFor(task) : [];
  const team = more(task).team;
  const open = tool && (tool === "clock" ? team?.mode === "page" && !task.archived : tools.includes(tool)) ? tool : null;
  return (
    <Page store={store} label={task.title || "任务"} onMenu={onMenu}>
      <article className="result">
        <header className="result-head">
          <button className="link-btn" onClick={() => go({ page: "tasks" })}>
            全部任务
          </button>
          {naming && editable ? (
            <IntroForm task={task} act={act} close={() => setNaming(false)} />
          ) : (
            <>
              <div className="result-title">
                <h1>{task.title || task.goal}</h1>
                {editable && !locked && (
                  <button className="icon-btn" onClick={() => setNaming(true)} aria-label="改标题和摘要">
                    <Icon name="pencil" size={16} />
                  </button>
                )}
              </div>
              {task.summary && <p className="result-summary">{task.summary}</p>}
            </>
          )}
          <p className={`sub tone-${line.tone}`} role="status">
            {busy ? `${line.text}…` : line.text}
            {!busy && task.checked !== null && ` · ${formatTime(task.checked)} 看过资料`}
          </p>
          {!task.archived && <IntroNote task={task} />}
          <div className="result-tools">
            {busy ? (
              <button className="btn btn-stop" disabled={saving} onClick={() => void act({ action: "stop" })}>
                停下
              </button>
            ) : task.archived ? (
              <button className="btn btn-soft" disabled={saving} onClick={() => void act({ action: "reopen" })}>
                放回来
              </button>
            ) : (
              <>
                {task.status === "error" && (
                  <button className="btn btn-primary" disabled={saving} onClick={() => void act({ action: "retry" })}>
                    再试一次
                  </button>
                )}
                {task.sources.some((s) => s.type !== "text") && (
                  <>
                    <button className="btn btn-soft" disabled={saving} onClick={() => void act({ action: "refresh" })}>
                      <Icon name="refresh" /> 重读资料
                    </button>
                    <button className="btn btn-soft" aria-pressed={task.watch} disabled={saving} onClick={() => void act({ action: "watch", enabled: !task.watch })}>
                      <Icon name="eye" /> {task.watch ? "在跟着更新" : "跟着更新"}
                    </button>
                  </>
                )}
                {team?.mode === "page" && (
                  <button className="btn btn-soft" aria-pressed={Boolean(team.routine?.enabled)} aria-expanded={open === "clock"} onClick={() => setTool(open === "clock" ? null : "clock")}>
                    <Icon name="clock" /> {clockLabel(task)}
                  </button>
                )}
                <button className="btn btn-quiet" disabled={saving} onClick={() => void act({ action: "archive" })}>
                  收起来
                </button>
                {tools.length > 0 && <ToolsMenu tools={tools} onOpen={setTool} />}
              </>
            )}
          </div>
        </header>
        {problem && (
          <p className="card-state bad" role="alert">
            {problem}
          </p>
        )}
        {open && <ToolPanel tool={open} store={store} task={task} act={act} go={go} close={() => setTool(null)} />}
        {task.sections.map((s) => (
          <SectionView key={s.id} section={s} changes={changes} act={act} locked={locked} sources={task.sources} onSource={setSource} />
        ))}
        {task.sections.length === 0 && busy && <div className="result-wait" aria-hidden="true" />}
        <Sources store={store} task={task} act={act} locked={locked} open={source} onOpen={setSource} />
        <History store={store} task={task} act={act} locked={locked || busy} />
      </article>
      {!task.archived && task.sections.length > 0 && (
        <div className="result-ask">
          <Composer placeholder={busy ? "等这一版好了再说" : "还想怎么改？"} onSend={(text) => act({ action: "refine", text })} />
        </div>
      )}
    </Page>
  );
}

interface Part {
  section: Section;
  changes: Map<string, Change>;
  act: Act;
  locked: boolean;
  sources: Source[];
  onSource: (id: string) => void;
}

function SectionView(props: Part) {
  const { section, act, locked } = props;
  const [adding, setAdding] = useState(false);
  const [checked, setChecked] = useState("");
  const done = section.rows.filter((r) => r.done).length;
  const care = section.attention ?? [];
  const letter = section.kind === "draft" && care.length > 0;
  return (
    <section className={`part part-${section.kind}`}>
      <div className="section-head">
        <h2>{section.title}</h2>
        {section.kind === "checklist" && (
          <span className="sub">
            {done}/{section.rows.length}
          </span>
        )}
        {section.kind === "draft" && <CopyDraft section={section} disabled={letter && checked !== draftStamp(section)} />}
      </div>
      {letter ? (
        <DraftCheck section={section} checked={checked === draftStamp(section)} onCheck={(on) => setChecked(on ? draftStamp(section) : "")} act={act} locked={locked} />
      ) : (
        care.length > 0 && (
          <ul className="part-care">
            {care.map((a) => (
              <li key={a}>{a}</li>
            ))}
          </ul>
        )
      )}
      <ul className="plain" {...(section.kind === "choice" ? { role: "radiogroup", "aria-label": section.title } : {})}>
        {section.rows.map((row) => (
          <RowView key={row.id} {...props} row={row} />
        ))}
      </ul>
      {section.kind !== "choice" &&
        !locked &&
        (adding ? (
          <RowForm label="" text="" save={(label, text) => act({ action: "add", section: section.id, label, text })} close={() => setAdding(false)} />
        ) : (
          <button className="btn btn-quiet part-add" onClick={() => setAdding(true)}>
            <Icon name="plus" size={16} /> 加一行
          </button>
        ))}
    </section>
  );
}

function RowView({ section, row, changes, act, locked, sources, onSource }: Part & { row: Row }) {
  const [mode, setMode] = useState<"view" | "edit" | "remove">("view");
  const change = changes.get(row.id);
  const name = row.label || row.text.slice(0, 18);
  const pickable = section.kind === "choice" || section.kind === "checklist";
  const face = (
    <>
      <span className="line-head">
        {row.label && <strong>{row.label}</strong>}
        {row.tag && <span className="chip">{row.tag}</span>}
        {change && <span className="chip chip-new">{change.kind === "added" ? "新加" : "有变化"}</span>}
        {row.amount !== undefined && <span className="line-amount">{money(row.amount, row.unit)}</span>}
      </span>
      {row.text && <span className="line-text">{row.text}</span>}
    </>
  );
  if (mode === "edit") {
    return (
      <li className="line">
        <RowForm label={row.label} text={row.text} save={(label, text) => act({ action: "edit", row: row.id, label, text })} close={() => setMode("view")} />
      </li>
    );
  }
  return (
    <li className={`line ${row.selected ? "on" : ""} ${row.done ? "done" : ""}`}>
      <div className="line-main">
        {pickable ? (
          <button
            className="line-face"
            role={section.kind === "choice" ? "radio" : "checkbox"}
            aria-checked={section.kind === "choice" ? row.selected : row.done}
            disabled={locked}
            onClick={() => {
              if (section.kind === "checklist") void act({ action: "toggle", row: row.id });
              else if (!row.selected) void act({ action: "choose", row: row.id });
            }}
          >
            <span className={`tick tick-${section.kind}`} aria-hidden="true">
              {(row.selected || row.done) && <Icon name="check" size={14} />}
            </span>
            <span className="line-body">{face}</span>
          </button>
        ) : (
          <div className="line-face">
            <span className="line-body">{face}</span>
          </div>
        )}
        {!locked && (
          <span className="line-tools">
            <button className="icon-btn" onClick={() => setMode("edit")} aria-label={`改「${name}」`}>
              <Icon name="pencil" size={16} />
            </button>
            {section.kind !== "choice" && (
              <button className="icon-btn" onClick={() => setMode("remove")} aria-label={`删掉「${name}」`}>
                <Icon name="trash" size={16} />
              </button>
            )}
          </span>
        )}
      </div>
      {mode === "remove" && (
        <div className="line-note" role="group" aria-label="确认删除">
          <span>删掉「{name}」？之后可以从以前的版本找回。</span>
          <button className="btn btn-stop" onClick={() => void act({ action: "remove", row: row.id })}>
            删掉
          </button>
          <button className="btn btn-quiet" onClick={() => setMode("view")}>
            留着
          </button>
        </div>
      )}
      {row.locked && (
        <div className="line-note">
          <span>{row.suggestion ? `DQX 现在建议：${row.suggestion}` : "这行是你写的，DQX 不会再动它。"}</span>
          {!locked && row.suggestion && (
            <>
              <button className="btn btn-soft" onClick={() => void act({ action: "accept", row: row.id })}>
                用它的
              </button>
              <button className="btn btn-quiet" onClick={() => void act({ action: "keep", row: row.id })}>
                留我的
              </button>
            </>
          )}
          {!locked && !row.suggestion && (
            <button className="btn btn-quiet" onClick={() => void act({ action: "unlock", row: row.id })}>
              交还给 DQX
            </button>
          )}
        </div>
      )}
      {(row.refs.length > 0 || change?.kind === "changed") && (
        <details className="more line-why">
          <summary>{row.refs.length > 0 ? `${row.refs.length} 处出处` : "原来怎么写"}</summary>
          {change?.kind === "changed" && <p className="sub">原来：{change.before}</p>}
          {row.refs.map((r, i) => {
            const from = sources.find((s) => s.id === r.source);
            return (
              <blockquote key={i}>
                {r.quote}
                {from && (
                  <button className="link-btn" onClick={() => onSource(from.id)}>
                    {from.name}
                  </button>
                )}
              </blockquote>
            );
          })}
        </details>
      )}
    </li>
  );
}

function RowForm({ label: label0, text: text0, save, close }: { label: string; text: string; save: (label: string, text: string) => Promise<boolean>; close: () => void }) {
  const [label, setLabel] = useState(label0);
  const [text, setText] = useState(text0);
  const [busy, setBusy] = useState(false);
  const submit = async () => {
    setBusy(true);
    const saved = await save(label.trim(), text.trim());
    setBusy(false);
    if (saved) close();
  };
  return (
    <form
      className="line-form"
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
      onKeyDown={(e) => {
        if (e.key === "Escape") close();
      }}
    >
      <input className="card-note" aria-label="标题" placeholder="标题" value={label} maxLength={180} onChange={(e) => setLabel(e.target.value)} />
      <textarea className="card-note" aria-label="内容" placeholder="内容" autoFocus rows={Math.min(10, Math.max(2, Math.ceil(text.length / 36)))} value={text} onChange={(e) => setText(e.target.value)} />
      <div className="card-actions">
        <button className="btn btn-primary" disabled={busy || !text.trim()}>
          {busy ? "正在存…" : "存下"}
        </button>
        <button type="button" className="btn btn-quiet" onClick={close}>
          算了
        </button>
      </div>
    </form>
  );
}

function CopyDraft({ section, disabled }: { section: Section; disabled: boolean }) {
  const [said, setSaid] = useState("");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(section.rows.map((r) => r.text).join("\n\n"));
      setSaid("已复制");
    } catch {
      setSaid("没复制成，选中文字再试");
    }
    setTimeout(() => setSaid(""), 2_000);
  };
  return (
    <button className="btn btn-soft" disabled={disabled} title={disabled ? "核对过才能复制" : undefined} onClick={() => void copy()} aria-live="polite">
      <Icon name="copy" size={16} /> {said || "复制"}
    </button>
  );
}

function Sources({ store, task, act, locked, open, onOpen }: { store: Store; task: Task; act: Act; locked: boolean; open: string | null; onOpen: (id: string | null) => void }) {
  useEffect(() => {
    if (open) document.getElementById(`source-${open}`)?.scrollIntoView({ block: "center" });
  }, [open]);
  return (
    <section className="part">
      <h2>资料</h2>
      {task.sources.length === 0 && <p className="sub">没带资料。</p>}
      <ul className="plain">
        {task.sources.map((s) => (
          <li key={s.id} id={`source-${s.id}`} className="source">
            <details open={open === s.id} onToggle={(e) => !e.currentTarget.open && open === s.id && onOpen(null)}>
              <summary>
                <Icon name={s.type === "url" ? "globe" : "file"} /> <span>{s.name}</span>
              </summary>
              <pre className="field-pre">{s.text || "还没读到内容。"}</pre>
              {s.truncated && <p className="sub">太长了，只读了前面一部分。</p>}
              {!locked && (
                <button className="btn btn-quiet" onClick={() => void act({ action: "detach", source: s.id })}>
                  不用这份了
                </button>
              )}
            </details>
          </li>
        ))}
      </ul>
      <TeamScope task={task} />
      {!locked && task.sources.length < 8 && <Attach store={store} onAdd={(added) => void act({ action: "attach", sources: added.map((m) => m.source) })} />}
    </section>
  );
}

function History({ store, task, act, locked }: { store: Store; task: Task; act: Act; locked: boolean }) {
  const [editions, setEditions] = useState<Edition[] | null>(null);
  const [problem, setProblem] = useState("");
  if (task.edition < 2) return null;
  const load = () => store.tasks.history(task).then(setEditions, (error: unknown) => setProblem(explain(error)));
  return (
    <details className="more part" onToggle={(e) => e.currentTarget.open && void load()}>
      <summary>以前的版本</summary>
      {problem && <p className="card-state bad">{problem}</p>}
      <ul className="plain">
        {(editions ?? [])
          .filter((e) => e.revision !== task.revision)
          .map((e) => (
            <li key={e.revision} className="set">
              <span className="set-main">
                {e.headline || `第 ${e.edition} 版`}
                <span className="sub">{formatTime(e.at)}</span>
              </span>
              <button className="btn btn-soft" disabled={locked} onClick={() => void act({ action: "restore", target: e.revision })}>
                回到这版
              </button>
            </li>
          ))}
      </ul>
    </details>
  );
}

function money(amount: number, unit = ""): string {
  const n = amount.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  return /^[$¥€£₩]$|^S\$$/.test(unit) ? `${unit}${n}` : `${n}${unit && ` ${unit}`}`;
}
