import { useMemo } from "react";
import type { Task } from "../api/pages";
import { Face } from "../components/Face";
import { InteractionTitle, NotificationCard } from "../components/Cards";
import { Composer } from "../components/Composer";
import { JobTag } from "../components/Jobs";
import { labelOf } from "../crew";
import { formatTime, safeText, timerWhat, watchPlan } from "../state/describe";
import { activity, chatRows, firstLine, itemView, jobsOf, superseded, unreacted, waitingElsewhere, type JobState } from "../state/selectors";
import type { State } from "../state/reducer";
import { useStoreState, useTasks, type Store } from "../state/store";
import { taskLine } from "../state/tasks";
import { Page } from "./Page";
import { TaskList } from "./Tasks";
import type { Go } from "./Shell";

interface Doing {
  key: string;
  bot: string | null;
  text: string;
  state: JobState | "watching";
  open: () => void;
}

/** What goes on without the owner: DQX's own reply, tasks, jobs other bots hold, items and watches. */
function doing(state: State, tasks: Task[], go: Go): Doing[] {
  const out: Doing[] = [];
  if (activity(state, "main") === "working") {
    const asked = chatRows(state, "main").findLast((r) => r.kind === "user");
    out.push({
      key: "main",
      bot: null,
      text: asked?.kind === "user" ? firstLine(asked.text) : "正在回你",
      state: "doing",
      open: () => go({ page: "chat" }),
    });
  }
  for (const task of tasks) {
    const working = taskLine(task).tone === "busy";
    if (task.archived || (!working && !task.watch)) continue;
    out.push({ key: task.id, bot: null, text: task.title || task.goal, state: working ? "doing" : "watching", open: () => go({ page: "task", id: task.id }) });
  }
  const bots = new Set(Object.values(state.threads).filter((t) => t.kind === "child").map((t) => t.bot));
  for (const bot of bots) {
    for (const job of jobsOf(state, bot)) {
      if (job.state !== "doing") continue;
      out.push({ key: job.key, bot, text: firstLine(job.task), state: job.state, open: () => go({ page: "bot", id: bot }) });
    }
  }
  for (const item of Object.values(state.items)) {
    if (item.status !== "open") continue;
    const view = itemView(state, item);
    if (view.waitingOn === "owner") continue;
    out.push({
      key: item.id,
      bot: null,
      text: view.stage ? `${safeText(item.title)}：${safeText(view.stage)}` : safeText(item.title),
      state: "doing",
      open: () => go({ page: "item", id: item.id }),
    });
  }
  for (const w of Object.values(state.watches)) {
    if (w.item !== null || w.status !== "active") continue;
    const plan = watchPlan(w.source);
    out.push({ key: w.id, bot: helperOf(state, w.thread), text: plan.prompt || plan.kind, state: "watching", open: () => go({ page: "chat" }) });
  }
  return out;
}

/** Timers that will go off, soonest first. */
function coming(state: State): { key: string; at: number; text: string }[] {
  return Object.values(state.timers)
    .filter((t) => t.status === "armed" && (t.item === null || state.items[t.item]?.status === "open"))
    .sort((a, b) => a.due_at - b.due_at)
    .map((t) => ({ key: t.id, at: t.due_at, text: timerWhat(t.input) || "提醒" }));
}

/** 12 月 16 日，周三 */
function dateLine(d: Date): string {
  return `${d.getMonth() + 1} 月 ${d.getDate()} 日，周${"日一二三四五六"[d.getDay()]}`;
}

function greeting(waiting: number, busy: number): string {
  if (waiting > 0) return `有 ${waiting} 件事等你确认。`;
  if (busy > 0) return `${busy} 件事在办，等消息就好。`;
  const hour = new Date().getHours();
  return hour < 11 ? "早，有什么事？" : hour < 18 ? "有什么事？" : "晚上好，有什么事？";
}

export function Today({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const state = useStoreState(store, (s) => s);
  const cards = useMemo(() => waitingElsewhere(state, ""), [state]);
  const { list: tasks } = useTasks(store);
  const busy = useMemo(() => doing(state, tasks, go), [state, tasks, go]);
  const fresh = tasks.filter((t) => t.unread || (t.status === "error" && !t.archived));
  const soon = useMemo(() => coming(state), [state]);
  const notes = useMemo(() => unreacted(state), [state]);
  const older = useMemo(() => superseded(state), [state]);
  return (
    <Page store={store} label="今天" onMenu={onMenu}>
      <header className="hello">
        <Face bot={null} size={96} />
        <div>
          <h1>{greeting(cards.length, busy.length)}</h1>
          <p className="sub">{dateLine(new Date())}</p>
        </div>
      </header>
      <Composer
        placeholder="Hey DQX，……"
        onSend={(text) => {
          store.send(text);
          go({ page: "chat" });
        }}
      />
      <div className="today">
        {cards.length > 0 && (
          <section>
            <h2>待确认</h2>
            <ul className="plain asks">
              {cards.map(({ card, item }) => (
                <li key={card.id}>
                  <button className="ask" onClick={() => go({ page: "waiting", id: card.id })}>
                    <InteractionTitle card={card} />
                    <span className="sub">{item ? safeText(item.title) : askedBy(state, card.turn)}</span>
                  </button>
                </li>
              ))}
            </ul>
          </section>
        )}
        {(busy.length > 0 || cards.length === 0) && (
        <section>
          <h2>在办</h2>
          {busy.length === 0 && <p className="sub">现在没有事在办。</p>}
          <ul className="plain">
            {busy.map((d) => (
              <li key={d.key}>
                <button className="doing" onClick={d.open}>
                  <Face bot={d.bot} size={40} />
                  <span className="doing-text">{d.text}</span>
                  {d.state === "watching" ? <span className="job-tag">盯着</span> : <JobTag state={d.state} />}
                </button>
              </li>
            ))}
          </ul>
        </section>
        )}
        {fresh.length > 0 && (
          <section>
            <h2>有新结果</h2>
            <TaskList tasks={fresh} go={go} />
          </section>
        )}
        {soon.length > 0 && (
          <section>
            <h2>接下来</h2>
            <ul className="plain soon">
              {soon.map((t) => (
                <li key={t.key}>
                  <time>{formatTime(t.at)}</time>
                  <span>{t.text}</span>
                </li>
              ))}
            </ul>
          </section>
        )}
        {notes.length > 0 && (
          <section className="today-notes">
            <h2>跟你说一声</h2>
            {notes.map((n) => {
              const item = n.item ? (state.items[n.item] ?? null) : null;
              return (
                <NotificationCard
                  key={n.id}
                  note={n}
                  item={item}
                  why={state.decisions[n.id]?.reason || null}
                  newer={older.has(n.id)}
                  command={state.commands[`feedback:${n.id}`]}
                  onReact={(r) => store.react(n.id, r)}
                  {...(item ? { onOpen: () => go({ page: "item", id: item.id }) } : {})}
                />
              );
            })}
          </section>
        )}
      </div>
    </Page>
  );
}

/** The helper a thread belongs to; null for the main bot, or when the thread is not known. */
function helperOf(state: State, thread: string | undefined): string | null {
  const bot = thread ? state.threads[thread]?.bot : undefined;
  return bot && bot !== (state.threads.main?.bot ?? "dqx") ? bot : null;
}

/** Which bot put up a card. */
export function askedBy(state: State, turn: string): string {
  const helper = helperOf(state, state.turns[turn]?.thread);
  return helper ? labelOf(helper) : "DQX";
}
