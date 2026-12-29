import { useEffect, useMemo, useState } from "react";
import { Rejected } from "../api/errors";
import type { Memory } from "../api/types";
import { Face } from "../components/Face";
import { JobRow } from "../components/Jobs";
import { labelOf, memberOf } from "../crew";
import { briefOf, confirmsOf, pluginsOf, wakesOf } from "../state/card";
import { leadOf } from "../state/conversations";
import { formatTime, timerWhat, watchPlan } from "../state/describe";
import { jobsOf } from "../state/selectors";
import { useStoreState, type Store } from "../state/store";
import { BotForm } from "./BotForm";
import { Page } from "./Page";
import type { Go } from "./Shell";

/** How many lines a row of the card shows before it points to the page that has all of them. */
const LINES = 3;

/** One helper's card, as a contact in WeChat: who it is, what it can do, and 发消息. */
export function BotPage({ store, name, go, onMenu }: { store: Store; name: string; go: Go; onMenu: () => void }) {
  const state = useStoreState(store, (s) => s);
  const jobs = useMemo(() => jobsOf(state, name), [state, name]);
  const [editing, setEditing] = useState(false);
  const label = labelOf(name);
  const { line } = memberOf(name);
  const bot = state.bots.find((b) => b.name === name);
  const lead = leadOf(state);
  const isLead = name === lead;
  const memories = useMemories(store, bot?.memory);
  if (state.loaded && state.bots.length > 0 && !bot) {
    return (
      <Page store={store} label="找不到这位助手" onMenu={onMenu}>
        <h1>找不到这位助手</h1>
      </Page>
    );
  }
  const wakes = wakesOf(state, name, lead);
  const timed = [
    ...wakes.timers.map((t) => `${timerWhat(t.input) || "提醒"} · ${formatTime(t.due_at)}`),
    ...wakes.watches.map((w) => {
      const plan = watchPlan(w.source);
      return plan.prompt || `盯${plan.kind}`;
    }),
  ];
  const plugins = bot ? pluginsOf(bot.tools) : [];
  const asks = bot ? confirmsOf(bot.tools) : "";
  const brief = bot ? briefOf(bot) : "";
  return (
    <Page store={store} label={label} onMenu={onMenu}>
      <header className="hello">
        <Face bot={isLead ? null : name} size={72} />
        <div className="hello-main">
          <h1>{label}</h1>
          {line && <p className="sub">{line}</p>}
        </div>
      </header>
      {editing && bot ? (
        <>
          <BotForm store={store} bots={state.bots} lead={lead} bot={bot} onDone={() => setEditing(false)} onCancel={() => setEditing(false)} />
          {!isLead && <Remove store={store} name={name} label={label} worked={Object.values(state.threads).some((t) => t.bot === name)} onGone={() => go({ page: "helpers" })} />}
        </>
      ) : (
        <>
          <dl className="vcard">
            {brief && (
              <>
                <dt>说明</dt>
                <dd className="vcard-text">{brief}</dd>
              </>
            )}
            {plugins.length > 0 && (
              <>
                <dt>能用的插件</dt>
                <dd className="vcard-chips">
                  {plugins.map((p) => (
                    <span key={p} className="chip">
                      {p}
                    </span>
                  ))}
                </dd>
              </>
            )}
            {asks && (
              <>
                <dt>要你确认</dt>
                <dd>{asks}</dd>
              </>
            )}
            {timed.length > 0 && (
              <>
                <dt>定时任务</dt>
                <dd>
                  <Lines lines={timed} more={() => go({ page: "schedule" })} />
                </dd>
              </>
            )}
            {memories.length > 0 && (
              <>
                <dt>记得你</dt>
                <dd>
                  <Lines lines={memories.map((m) => m.text)} more={isLead ? () => go({ page: "settings" }) : undefined} />
                </dd>
              </>
            )}
          </dl>
          {bot && (
            <div className="card-actions vcard-actions">
              <button className="btn btn-primary" onClick={() => go(isLead ? { page: "chat" } : { page: "dm", id: name })}>
                发消息
              </button>
              <button className="btn btn-soft" onClick={() => setEditing(true)}>
                编辑
              </button>
              {!isLead && (
                <button className="btn btn-soft" onClick={() => go({ page: "share", id: name })}>
                  分享给朋友
                </button>
              )}
            </div>
          )}
          {!isLead && jobs.length > 0 && (
            <details className="more vcard-jobs">
              <summary>办过的事 {jobs.length}</summary>
              <ul className="jobs">
                {jobs.map((job) => (
                  <JobRow key={job.key} job={job} showBot={false} store={store} />
                ))}
              </ul>
            </details>
          )}
        </>
      )}
    </Page>
  );
}

/** A few lines, and the way to the rest when there are more. */
function Lines({ lines, more }: { lines: string[]; more?: (() => void) | undefined }) {
  return (
    <>
      <ul className="plain vcard-lines">
        {lines.slice(0, LINES).map((l, i) => (
          <li key={i}>{l}</li>
        ))}
      </ul>
      {lines.length > LINES && (more ? <button className="link-btn" onClick={more}>{`全部 ${lines.length} 条`}</button> : <span className="sub">{`还有 ${lines.length - LINES} 条`}</span>)}
    </>
  );
}

/** What a bot remembers about the owner, newest first. Read once per card; a failed read leaves the row out. */
function useMemories(store: Store, memory: string | undefined): Memory[] {
  const [list, setList] = useState<{ of: string; items: Memory[] } | null>(null);
  useEffect(() => {
    if (!memory) return;
    let live = true;
    store.memories(memory).then(
      (items) => live && setList({ of: memory, items: [...items].sort((a, b) => b.updated_at - a.updated_at) }),
      () => live && setList({ of: memory, items: [] }),
    );
    return () => {
      live = false;
    };
  }, [store, memory]);
  return list && list.of === memory ? list.items : [];
}

/** Deleting asks once more. The server keeps a bot that has ever worked, so the page says so instead of offering it. */
function Remove({ store, name, label, worked, onGone }: { store: Store; name: string; label: string; worked: boolean; onGone: () => void }) {
  const [phase, setPhase] = useState<"idle" | "asking" | "busy">("idle");
  const [failed, setFailed] = useState("");
  const remove = () => {
    setPhase("busy");
    store.deleteBot(name).then(onGone, (error: unknown) => {
      setPhase("idle");
      setFailed(error instanceof Rejected && error.status === 409 ? "它办过事，删不掉。" : "没删成，再试一次。");
    });
  };
  return (
    <section className="stop-all bot-remove">
      <div className="set-main">
        <strong>删掉 {label}</strong>
        {worked && <span className="sub">它办过事，记录要留着，删不掉。</span>}
        {failed && (
          <span className="job-tag job-failed" role="alert">
            {failed}
          </span>
        )}
      </div>
      {!worked &&
        (phase === "idle" ? (
          <button className="btn btn-stop" onClick={() => setPhase("asking")}>
            删掉
          </button>
        ) : (
          <span className="set-actions">
            <button className="btn btn-deny" disabled={phase === "busy"} onClick={remove}>
              真的删掉
            </button>
            <button className="btn btn-soft" disabled={phase === "busy"} onClick={() => setPhase("idle")}>
              留着
            </button>
          </span>
        ))}
    </section>
  );
}

export function NewBotPage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const bots = useStoreState(store, (s) => s.bots);
  const lead = useStoreState(store, leadOf);
  return (
    <Page store={store} label="自己建一个" onMenu={onMenu}>
      <h1>自己建一个</h1>
      {bots.length > 0 && <BotForm store={store} bots={bots} lead={lead} bot={null} onDone={(name) => go({ page: "bot", id: name })} onCancel={() => go({ page: "add" })} />}
    </Page>
  );
}
