import { useState } from "react";
import { Face, GroupFace, IconFace } from "../components/Face";
import { Icon } from "../components/Icon";
import { labelOf, memberOf } from "../crew";
import { leadOf } from "../state/conversations";
import { useStoreState, type Store } from "../state/store";
import { Page } from "./Page";
import type { Go, Route } from "./Shell";

/** Past this many, the list gets a search box; below it the box is one more thing to look at. */
const SEARCH_FROM = 9;

/** 通讯录's list, as in WeChat: 添加助手 on top, then the helpers, then the group. */
export function ContactsList({ store, route, go, drawer, onClose }: { store: Store; route: Route; go: Go; drawer: boolean; onClose: () => void }) {
  const bots = useStoreState(store, (s) => s.bots);
  const lead = useStoreState(store, leadOf);
  const members = useStoreState(store, (s) => s.group?.members);
  const [query, setQuery] = useState("");
  const people = [...bots.filter((b) => b.name === lead), ...bots.filter((b) => b.name !== lead)].map((b) => ({
    name: b.name,
    label: labelOf(b.name),
    line: memberOf(b.name).line,
  }));
  const q = query.trim().toLowerCase();
  const shown = q ? people.filter((p) => `${p.label} ${p.line}`.toLowerCase().includes(q)) : people;
  const on = (name: string) => ((route.page === "bot" || route.page === "share") && route.id === name) || (route.page === "helpers" && name === lead);
  return (
    <aside className={`rail contacts ${drawer ? "open" : ""}`} aria-label="通讯录">
      <div className="rail-head">
        <strong className="rail-title">通讯录</strong>
        <button className="icon-btn drawer-close" onClick={onClose} aria-label="关闭列表">
          <Icon name="x" size={18} />
        </button>
      </div>
      {people.length >= SEARCH_FROM && <input className="rail-search" type="search" placeholder="搜索" aria-label="搜索助手" value={query} onChange={(e) => setQuery(e.target.value)} />}
      <div className="rail-body">
        <div className="rail-group">
          <button className="conv" aria-current={route.page === "add" || route.page === "new-bot" ? "page" : undefined} onClick={() => go({ page: "add" })}>
            <IconFace name="plus" />
            <span className="conv-main">
              <strong>添加助手</strong>
            </span>
          </button>
        </div>
        <div className="rail-group" role="group" aria-label="助手">
          <span className="rail-cap">助手</span>
          {shown.map((p) => (
            <button key={p.name} className="conv" aria-current={on(p.name) ? "page" : undefined} onClick={() => go({ page: "bot", id: p.name })}>
              <Face bot={p.name === lead ? null : p.name} size={44} />
              <span className="conv-main">
                <strong>{p.label}</strong>
                {p.line && <span className="conv-line">{p.line}</span>}
              </span>
            </button>
          ))}
          {(!q || "工程师".includes(q)) && (
            <button className="conv" aria-current={route.page === "engineer" || route.page === "jobs" ? "page" : undefined} onClick={() => go({ page: "engineer" })}>
              <IconFace name="tool" />
              <span className="conv-main">
                <strong>工程师</strong>
                <span className="conv-line">{ENGINEER.line}</span>
              </span>
            </button>
          )}
        </div>
        {bots.length > 0 && !q && (
          <div className="rail-group" role="group" aria-label="群聊">
            <span className="rail-cap">群聊</span>
            <button className="conv" aria-current={route.page === "group" ? "page" : undefined} onClick={() => go({ page: "group" })}>
              <GroupFace members={members ?? bots.map((b) => b.name)} lead={lead} />
              <span className="conv-main">
                <strong>群聊</strong>
              </span>
            </button>
          </div>
        )}
      </div>
    </aside>
  );
}

/** The engineer is not a bot of DQX's: it runs Codex or DeepSeek Harness on a Mac, on a copy of the code. */
const ENGINEER = {
  line: "把代码交给它改",
  brief: "改的是一份副本，你的项目不会动。改好的看过再下载。",
  brain: "Codex 或 DeepSeek Harness，在装了它们的 Mac 上",
};

export function EngineerCard({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  return (
    <Page store={store} label="工程师" onMenu={onMenu}>
      <header className="hello">
        <IconFace name="tool" size={72} />
        <div className="hello-main">
          <h1>工程师</h1>
          <p className="sub">{ENGINEER.line}</p>
        </div>
      </header>
      <dl className="vcard">
        <dt>说明</dt>
        <dd>{ENGINEER.brief}</dd>
        <dt>谁来想</dt>
        <dd>{ENGINEER.brain}</dd>
      </dl>
      <div className="card-actions vcard-actions">
        <button className="btn btn-primary" onClick={() => go({ page: "jobs", id: "new" })}>
          交一件事
        </button>
        <button className="btn btn-soft" onClick={() => go({ page: "jobs" })}>
          办过的事
        </button>
      </div>
    </Page>
  );
}
