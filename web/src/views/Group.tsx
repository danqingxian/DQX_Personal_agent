import { memo, useEffect, useMemo, useState } from "react";
import type { Bot, Group } from "../api/types";
import { Composer } from "../components/Composer";
import { Face } from "../components/Face";
import { Icon } from "../components/Icon";
import { Markdown } from "../components/Markdown";
import { labelOf, memberOf, toLabels, toNames } from "../crew";
import { markRead } from "../state/read";
import { GROUP } from "../state/reducer";
import { groupRows, type GroupRow } from "../state/selectors";
import { useConnection, useStoreState, type Store } from "../state/store";
import { ConnectionBanner } from "./Chat";
import type { Go } from "./Shell";
import { useStick } from "./stick";

/** Several bots and the owner in one conversation. Who is named answers; nobody named, the chosen one does. */
export function GroupPage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const state = useStoreState(store, (s) => s);
  const connection = useConnection(store);
  const rows = useMemo(() => groupRows(state), [state]);
  const names = useMemo(() => state.bots.map((b) => b.name), [state.bots]);
  const [editing, setEditing] = useState(false);
  const { ref: scroller, onScroll } = useStick(rows);
  const { group } = state;
  const setup = !group || editing;
  const said = state.timeline.length;
  // Read while it is on screen, as a helper's own chat is.
  useEffect(() => {
    const mark = () => {
      if (document.visibilityState === "visible") markRead(GROUP, said);
    };
    mark();
    document.addEventListener("visibilitychange", mark);
    return () => document.removeEventListener("visibilitychange", mark);
  }, [said]);
  return (
    <main className="chat" aria-label="群聊">
      <header className="chat-head">
        <button className="icon-btn menu-btn" onClick={onMenu} aria-label="打开列表">
          <Icon name="panel" size={20} />
        </button>
        <div className="chat-title">
          <div className="chat-name">群聊</div>
          {group && <div className="chat-sub">{group.members.map(labelOf).join("、")}</div>}
        </div>
        {group && (
          <button className="btn btn-soft" onClick={() => setEditing(!editing)}>
            {editing ? "回到群聊" : "换人"}
          </button>
        )}
      </header>
      <ConnectionBanner connection={connection} />
      {setup ? (
        <div className="messages">
          {state.bots.length > 0 && <Setup key={group ? "edit" : "new"} store={store} bots={state.bots} group={group} onDone={() => setEditing(false)} />}
        </div>
      ) : (
        <>
          <div className="messages" ref={scroller} onScroll={onScroll}>
            <div className="messages-inner">
              {rows.length === 0 && (
                <div className="empty-chat">
                  <p>点名谁，谁就答。不点名，{labelOf(group.default)} 来答。</p>
                </div>
              )}
              {rows.map((row) => (
                <Line key={row.key} row={row} names={names} onWaiting={(id) => go({ page: "waiting", id })} onResend={(id) => store.resend(id)} />
              ))}
            </div>
          </div>
          <Composer
            placeholder="跟大家说一句，打 @ 点名"
            mentions={group.members.map(labelOf)}
            onSend={(text) => store.send(toNames(text, group.members), GROUP)}
          />
        </>
      )}
    </main>
  );
}

interface LineProps {
  row: GroupRow;
  names: string[];
  onWaiting: (card: string) => void;
  onResend: (request_id: string) => void;
}

const Line = memo(
  function Line({ row, names, onWaiting, onResend }: LineProps) {
    if (row.kind === "outgoing" || (row.kind === "said" && row.speaker === "owner")) {
      return (
        <div className="row user turn">
          <div className={`bubble user ${row.kind === "outgoing" ? "pending" : ""}`}>{toLabels(row.text, names)}</div>
          {row.kind === "outgoing" && !row.failed && (
            <span className="bubble-note" role="status">
              发送中…
            </span>
          )}
          {row.kind === "outgoing" && row.failed && (
            <span className="bubble-note bad" role="alert">
              没发出去 ·{" "}
              <button className="link-btn" onClick={() => onResend(row.key)}>
                重发
              </button>
            </span>
          )}
        </div>
      );
    }
    const bot = row.kind === "said" ? row.speaker : row.bot;
    return (
      <div className="row assistant turn">
        <Face bot={bot} size={36} />
        <div className="assistant-col">
          <strong className="speaker">{labelOf(bot)}</strong>
          {row.kind === "said" && (
            <div className="bubble assistant rich">
              <Markdown text={toLabels(row.text, names)} />
            </div>
          )}
          {row.kind === "busy" &&
            (row.asking ? (
              <button className="link-btn" onClick={() => onWaiting(row.asking as string)}>
                有件事等你确认
              </button>
            ) : (
              <div className="thinking" role="status" aria-label={`${labelOf(bot)} 正在回`}>
                <span />
                <span />
                <span />
              </div>
            ))}
          {row.kind === "failed" && (
            <div className="notice" role="alert">
              <span className="notice-title">这条没答完</span>
              {row.reason && <span className="notice-detail">{row.reason}</span>}
            </div>
          )}
        </div>
      </div>
    );
  },
  // Rows are rebuilt on every event, so compare what they say.
  (a, b) => a.names === b.names && JSON.stringify(a.row) === JSON.stringify(b.row),
);

function Setup({ store, bots, group, onDone }: { store: Store; bots: Bot[]; group: Group | null; onDone: () => void }) {
  const [members, setMembers] = useState<string[]>(group?.members ?? bots.map((b) => b.name));
  const [lead, setLead] = useState(group?.default ?? bots[0]?.name ?? "");
  const [phase, setPhase] = useState<"idle" | "busy" | "failed">("idle");
  const answers = members.includes(lead) ? lead : (members[0] ?? "");
  const save = () => {
    setPhase("busy");
    store.setGroup(members, answers).then(onDone, () => setPhase("failed"));
  };
  return (
    <div className="messages-inner group-setup">
      <h1>{group ? "谁在群里" : "拉个群"}</h1>
      <ul className="plain">
        {bots.map((b) => (
          <li key={b.name}>
            <label className="check-row">
              <input
                type="checkbox"
                checked={members.includes(b.name)}
                onChange={(e) => setMembers(e.target.checked ? [...members, b.name] : members.filter((m) => m !== b.name))}
              />
              <Face bot={b.name} size={40} />
              <span className="set-main">
                <strong>{labelOf(b.name)}</strong>
                <span className="sub">{memberOf(b.name).line}</span>
              </span>
            </label>
          </li>
        ))}
      </ul>
      <label className="form-field">
        <span>没点名的时候，谁来答</span>
        <select value={answers} onChange={(e) => setLead(e.target.value)}>
          {members.map((m) => (
            <option key={m} value={m}>
              {labelOf(m)}
            </option>
          ))}
        </select>
      </label>
      {phase === "failed" && (
        <p className="card-state bad" role="alert">
          没存上，再试一次。
        </p>
      )}
      <div className="card-actions">
        <button className="btn btn-primary" disabled={members.length < 2 || phase === "busy"} onClick={save}>
          {phase === "busy" ? "正在存…" : group ? "存下" : "开群"}
        </button>
        {members.length < 2 && <span className="sub">至少选两个。</span>}
      </div>
    </div>
  );
}
