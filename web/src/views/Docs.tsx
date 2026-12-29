import { useState } from "react";
import type { Task, TaskMore } from "../api/pages";
import { Face } from "../components/Face";
import { Icon } from "../components/Icon";
import { labelOf } from "../crew";
import { leadOf } from "../state/conversations";
import { formatTime, safeText } from "../state/describe";
import { useStoreState, useTasks, type Store } from "../state/store";
import { taskLine } from "../state/tasks";
import { briefLines, dayKey, ICON, kindOf, Licences, say, useRead, type Instance, type Library, type ViewRow } from "./Records";
import { Page } from "./Page";
import type { Go } from "./Shell";

export type Who = "all" | "bots" | "mine";
const WHO: [Who, string][] = [
  ["all", "全部"],
  ["bots", "助手写的"],
  ["mine", "我记的"],
];
const SEARCH_FROM = 9;

/** One line of 文档: a page a helper wrote, or a record book the owner keeps. */
interface Doc {
  key: string;
  /** A record book reads its own one-line state, such as today's habits. */
  book?: { id: string; kind: string; title: string };
  by: string | null;
  name: string;
  meta: string;
  tone: string;
  updated: number;
  open: () => void;
  glyph: { kind: string; icon: string } | null;
}

/** Pages the helpers wrote and the owner's record books in one list, newest first; each opens its own page. */
export function DocsPage({ store, go, onMenu, who: start = "all" }: { store: Store; go: Go; onMenu: () => void; who?: Who }) {
  const { list, loaded } = useTasks(store);
  const lead = useStoreState(store, leadOf);
  const [tick, setTick] = useState(0);
  const lib = useRead<Library>(store, "/spaces", tick);
  const [who, setWho] = useState<Who>(start);
  const [query, setQuery] = useState("");
  const [adding, setAdding] = useState(false);

  const pages = list.filter((t) => !t.archived).map((t) => pageDoc(t, lead, go));
  const books = lib.s === "ok" ? lib.v.instances.map((b) => bookDoc(b, lib.v, go)) : [];
  const all = [...pages, ...books].sort((a, b) => b.updated - a.updated);
  const q = query.trim().toLowerCase();
  const shown = all.filter((d) => (who === "all" || (who === "bots") === (d.by !== null)) && (!q || `${d.name} ${d.meta}`.toLowerCase().includes(q)));
  const kept = list.filter((t) => t.archived);

  return (
    <Page store={store} label="文档" onMenu={onMenu}>
      <div className="section-head">
        <h1>文档</h1>
        <button className="btn btn-primary" aria-expanded={adding} onClick={() => setAdding(!adding)}>
          <Icon name="plus" /> 新建
        </button>
      </div>
      {adding && <NewDoc store={store} go={go} lib={lib.s === "ok" ? lib.v : null} />}
      <div className="docs-bar">
        <div className="seg" role="group" aria-label="看谁写的">
          {WHO.map(([value, label]) => (
            <button key={value} aria-pressed={who === value} onClick={() => setWho(value)}>
              {label}
            </button>
          ))}
        </div>
        {all.length >= SEARCH_FROM && <input className="rail-search docs-search" type="search" placeholder="搜索" aria-label="搜索文档" value={query} onChange={(e) => setQuery(e.target.value)} />}
      </div>
      {lib.s === "err" && who !== "bots" && (
        <p className="card-state bad" role="alert">
          我记的没读到：{lib.text}{" "}
          <button className="link-btn" onClick={() => setTick((n) => n + 1)}>
            再试
          </button>
        </p>
      )}
      {!loaded || lib.s === "wait" ? (
        all.length === 0 && <p className="sub">正在读…</p>
      ) : (
        shown.length === 0 && <p className="sub">{q ? `没有找到「${query.trim()}」。` : "还没有文档。"}</p>
      )}
      <ul className="plain docs-list">
        {shown.map((d) => (
          <li key={d.key}>
            <button className="doc-row" onClick={d.open}>
              {d.glyph ? (
                <span className={`rec-glyph is-${d.glyph.kind}`}>
                  <Icon name={d.glyph.icon} />
                </span>
              ) : (
                <Face bot={d.by === lead ? null : d.by} size={40} />
              )}
              <span className="doc-main">
                <strong>{d.name}</strong>
                {d.book ? <BookMeta store={store} book={d.book} /> : <span className={`sub ${d.tone ? `tone-${d.tone}` : ""}`}>{d.meta}</span>}
              </span>
              <time className="sub">{formatTime(d.updated)}</time>
            </button>
          </li>
        ))}
      </ul>
      {kept.length > 0 && who !== "mine" && (
        <details className="more task-kept">
          <summary>收起来的 {kept.length} 页</summary>
          <ul className="plain docs-list">
            {kept.map((t) => {
              const d = pageDoc(t, lead, go);
              return (
                <li key={d.key}>
                  <button className="doc-row" onClick={d.open}>
                    <Face bot={d.by === lead ? null : d.by} size={40} />
                    <span className="doc-main">
                      <strong>{d.name}</strong>
                      <span className="sub">{d.meta}</span>
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        </details>
      )}
    </Page>
  );
}

function pageDoc(t: Task, lead: string, go: Go): Doc {
  const by = (t as Task & TaskMore).team?.lead ?? lead;
  const line = taskLine(t);
  const who = by === lead ? "DQX" : labelOf(by);
  // A page that is being written or went wrong says so; a settled one says what its last version changed.
  const meta = [who, safeText(line.text)].filter(Boolean).join(" · ");
  return { key: `p${t.id}`, by, name: safeText(t.title || t.goal), meta, tone: line.tone, updated: t.updated, open: () => go({ page: "task", id: t.id }), glyph: null };
}

function bookDoc(b: Instance, lib: Library, go: Go): Doc {
  const kind = kindOf(b.kind);
  const title = lib.catalog.find((c) => c.id === b.kind)?.title ?? "小应用";
  return { key: `b${b.id}`, book: { id: b.id, kind: b.kind, title }, by: null, name: safeText(b.title || title), meta: `你 · ${title}`, tone: "", updated: b.updated, open: () => go({ page: "records", id: b.id }), glyph: { kind, icon: ICON[kind] } };
}

function BookMeta({ store, book }: { store: Store; book: { id: string; kind: string; title: string } }) {
  const view = useRead<{ rows: ViewRow[] }>(store, `/spaces/${encodeURIComponent(book.id)}/view`, 0);
  const brief = view.s === "ok" && view.v.rows.length > 0 ? briefLines(kindOf(book.kind), view.v.rows, dayKey(new Date()))[0] : "";
  return <span className="sub">{["你", brief || book.title].join(" · ")}</span>;
}

/** A page a helper writes, or a new record book of one of the kinds the server offers. */
function NewDoc({ store, go, lib }: { store: Store; go: Go; lib: Library | null }) {
  const [making, setMaking] = useState("");
  const [fail, setFail] = useState("");
  const make = async (kind: string) => {
    setMaking(kind);
    setFail("");
    try {
      const inst = await store.call<Instance>("POST", "/spaces", { request_id: crypto.randomUUID(), kind, title: "" });
      go({ page: "records", id: inst.id });
    } catch (error) {
      setFail(say(error));
      setMaking("");
    }
  };
  return (
    <div className="doc-new">
      <ul className="plain docs-list">
        <li>
          <button className="doc-row" onClick={() => go({ page: "new" })}>
            <span className="rec-glyph is-other">
              <Icon name="sparkle" />
            </span>
            <span className="doc-main">
              <strong>交给助手写一页</strong>
              <span className="sub">行程、比较、清单、草稿</span>
            </span>
          </button>
        </li>
        {lib?.catalog.map((c) => {
          const kind = kindOf(c.id);
          return (
            <li key={c.id}>
              <button className="doc-row" disabled={making !== ""} onClick={() => void make(c.id)}>
                <span className={`rec-glyph is-${kind}`}>
                  <Icon name={ICON[kind]} />
                </span>
                <span className="doc-main">
                  <strong>{making === c.id ? "正在打开…" : c.title}</strong>
                  <span className="sub">{c.summary}</span>
                </span>
              </button>
            </li>
          );
        })}
      </ul>
      {fail && (
        <p className="card-state bad" role="alert">
          没能新开一本：{fail}
        </p>
      )}
      {lib && lib.catalog.length > 0 && <Licences />}
    </div>
  );
}
