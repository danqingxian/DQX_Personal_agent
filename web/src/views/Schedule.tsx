import { useMemo, useState } from "react";
import type { Item } from "../api/types";
import { Face } from "../components/Face";
import { labelOf } from "../crew";
import { leadOf } from "../state/conversations";
import { everyText, formatTime, readDeadline, safeText, timerWhat, watchPlan } from "../state/describe";
import { cronText, plans, routineText, runs, type Page as Listed, type Plan, type Run } from "../state/schedule";
import { useStoreState, useTasks, type Store } from "../state/store";
import { Page } from "./Page";
import type { Go } from "./Shell";

const RECENT = 6;

/** What runs on its own clock, under the helper that runs it: timers, watches, items and pages that look again. */
export function SchedulePage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const state = useStoreState(store, (s) => s);
  const { list } = useTasks(store);
  const lead = leadOf(state);
  const [kept, setKept] = useState<ReadonlySet<string>>(() => new Set());
  const keep = (id: string) => setKept((k) => new Set(k).add(id));
  const { groups, ended } = useMemo(() => plans(state, list as Listed[], lead, kept), [state, list, lead, kept]);
  const recent = useMemo(() => runs(state).slice(0, RECENT), [state]);
  const chatOf = (bot: string) => () => go(bot === lead ? { page: "chat" } : { page: "dm", id: bot });
  return (
    <Page store={store} label="定时任务" onMenu={onMenu}>
      <div className="plans">
        <h1>定时任务</h1>
        <NewPlan store={store} go={go} />
        {groups.length === 0 && <p className="sub">还没有定时任务。</p>}
        {groups.map((g) => (
          <section key={g.bot} className="plan-group">
            <h2 className="plan-who">
              <Face bot={g.bot === lead ? null : g.bot} size={24} />
              {g.bot === lead ? "DQX" : labelOf(g.bot)}
            </h2>
            <ul className="plain plan-list">
              {g.plans.map((p) => (
                <PlanRow key={p.key} store={store} plan={p} open={openOf(p, go, chatOf(p.bot))} keep={keep} />
              ))}
            </ul>
          </section>
        ))}
        {recent.length > 0 && <Recent runs={recent} state={state} go={go} chatOf={chatOf} />}
        {ended.length > 0 && <Ended items={ended} go={go} />}
      </div>
    </Page>
  );
}

function openOf(plan: Plan, go: Go, chat: () => void): () => void {
  if (plan.kind === "item") return () => go({ page: "item", id: plan.item.id });
  if (plan.kind === "page") return () => go({ page: "task", id: plan.page.id });
  return chat;
}

/** A new one is asked for in words, in DQX's chat; DQX sets it up and asks before it starts. */
function NewPlan({ store, go }: { store: Store; go: Go }) {
  const [text, setText] = useState("");
  const add = () => {
    const t = text.trim();
    if (!t) return;
    store.send(t);
    setText("");
    go({ page: "chat" });
  };
  return (
    <div className="plan-new">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          add();
        }}
      >
        <input value={text} onChange={(e) => setText(e.target.value)} placeholder="比如：每天 8 点把今天的日程发给我" aria-label="新建定时任务" />
        <button className="btn btn-primary" disabled={!text.trim()}>
          添加
        </button>
      </form>
      <button className="link-btn" onClick={() => go({ page: "watch" })}>
        盯网页上的一行 ›
      </button>
    </div>
  );
}

function PlanRow({ store, plan, open, keep }: { store: Store; plan: Plan; open: () => void; keep: (page: string) => void }) {
  const { name, when, last, paused } = words(plan);
  const key = plan.kind === "item" ? `item:${plan.item.id}` : plan.kind === "timer" ? `wake:${plan.timer.id}` : plan.kind === "watch" ? `wake:${plan.watch.id}` : "";
  const command = useStoreState(store, (s) => (key ? s.commands[key] : undefined));
  const [problem, setProblem] = useState("");
  const wrong = problem || (command?.phase === "failed" || command?.phase === "conflict" ? command.message : "");
  return (
    <li className={`plan ${paused ? "off" : ""}`}>
      <button className="plan-main" onClick={open}>
        <strong>{name}</strong>
        <span className="sub">{[when, last].filter(Boolean).join(" · ")}</span>
        {wrong && (
          <span className="plan-error" role="alert">
            {wrong}
          </span>
        )}
      </button>
      <Control store={store} plan={plan} onProblem={setProblem} keep={keep} />
    </li>
  );
}

function words(plan: Plan): { name: string; when: string; last: string; paused: boolean } {
  const last = plan.kind === "page" ? safeText(plan.page.headline) : lastText(plan.last);
  switch (plan.kind) {
    case "timer": {
      const t = plan.timer;
      const repeat = cronText(t.schedule, t.due_at);
      return { name: timerWhat(t.input) || "提醒", when: repeat ?? `${formatTime(t.due_at)}${t.schedule ? "" : " · 一次"}`, last, paused: false };
    }
    case "watch": {
      const w = plan.watch;
      const p = watchPlan(w.source);
      const every = w.interval === 86400 ? "每天" : everyText(w.interval);
      return { name: p.prompt || `盯${p.kind}`, when: every ? `${every}看一次` : "", last, paused: false };
    }
    case "item": {
      const i = plan.item;
      const paused = i.status === "paused";
      const stage = typeof i.state.stage === "string" ? safeText(i.state.stage) : "";
      // A reply is waited for until its deadline; when the inbox is checked next is not the owner's business.
      const until = i.state.kind === "reply" ? readDeadline(i.state.deadline) : null;
      const when = paused ? "已暂停" : i.state.kind === "reply" ? [stage || "等回信", until ? `等到 ${until.wall}` : ""].filter(Boolean).join(" · ") : plan.next !== null ? `下次 ${formatTime(plan.next)}` : stage;
      return { name: safeText(i.title), when, last: last || (when.includes(stage) ? "" : stage), paused };
    }
    case "page": {
      const pg = plan.page;
      const name = safeText(pg.title || pg.goal);
      if (plan.routine) return { name, when: routineText(plan.routine), last, paused: !plan.routine.enabled };
      return { name, when: "observer" in pg ? "盯着一行" : "资料变了就更新", last, paused: !pg.watch };
    }
  }
}

function lastText(run: Run | null): string {
  if (!run) return "";
  if (run.state === "doing") return "在办";
  if (run.state === "failed") return "上次没办完";
  return run.text ? `上次：${safeText(run.text)}` : "";
}

/** Items and pages pause and resume; a timer or watch on its own can only be stopped, for good. */
function Control({ store, plan, onProblem, keep }: { store: Store; plan: Plan; onProblem: (text: string) => void; keep: (page: string) => void }) {
  if (plan.kind === "item") return <ItemSwitch store={store} item={plan.item} />;
  if (plan.kind === "page") return <PageSwitch store={store} plan={plan} onProblem={onProblem} keep={keep} />;
  return <Stop store={store} plan={plan} />;
}

function ItemSwitch({ store, item }: { store: Store; item: Item }) {
  const command = useStoreState(store, (s) => s.commands[`item:${item.id}`]);
  const busy = command?.phase === "sending" || command?.phase === "accepted";
  const on = item.status === "open";
  return <Switch on={on} busy={busy} label={safeText(item.title)} flip={() => store.itemAction(item, on ? "pause" : "resume")} />;
}

function PageSwitch({ store, plan, onProblem, keep }: { store: Store; plan: Extract<Plan, { kind: "page" }>; onProblem: (text: string) => void; keep: (page: string) => void }) {
  const [busy, setBusy] = useState(false);
  const on = plan.routine ? plan.routine.enabled : plan.page.watch;
  const flip = async () => {
    setBusy(true);
    onProblem("");
    keep(plan.page.id);
    const wrong = await store.tasks.change(plan.page, plan.routine ? { action: "routine", enabled: !on } : { action: "watch", enabled: !on });
    setBusy(false);
    onProblem(wrong ?? "");
  };
  return <Switch on={on} busy={busy} label={safeText(plan.page.title || plan.page.goal)} flip={() => void flip()} />;
}

function Switch({ on, busy, label, flip }: { on: boolean; busy: boolean; label: string; flip: () => void }) {
  return <button className="switch" role="switch" aria-checked={on} aria-label={label} disabled={busy} onClick={flip} />;
}

function Stop({ store, plan }: { store: Store; plan: Extract<Plan, { kind: "timer" | "watch" }> }) {
  const id = plan.kind === "timer" ? plan.timer.id : plan.watch.id;
  const command = useStoreState(store, (s) => s.commands[`wake:${id}`]);
  const [asking, setAsking] = useState(false);
  const busy = command?.phase === "sending" || command?.phase === "accepted";
  if (asking) {
    return (
      <span className="plan-stop">
        <span className="sub">停了不能恢复</span>
        <button className="btn btn-small btn-deny" disabled={busy} onClick={() => (store.stopWake(plan.kind, id), setAsking(false))}>
          停止
        </button>
        <button className="btn btn-small btn-outline" onClick={() => setAsking(false)}>
          不停
        </button>
      </span>
    );
  }
  return (
    <button className="btn btn-small btn-quiet" disabled={busy} onClick={() => setAsking(true)}>
      {busy ? "在停…" : command?.phase === "failed" ? "再停一次" : "停止"}
    </button>
  );
}

const RAN: Record<Run["state"], string> = { done: "", doing: "在办", failed: "没办完" };

function Recent({ runs, state, go, chatOf }: { runs: Run[]; state: ReturnType<Store["getState"]>; go: Go; chatOf: (bot: string) => () => void }) {
  return (
    <details className="more plan-group plan-runs">
      <summary>最近执行</summary>
      <ul className="plain plan-list">
        {runs.map((r) => {
          const item = Object.values(state.items).find((i) => i.thread === r.thread);
          const open = item ? () => go({ page: "item", id: item.id }) : chatOf(state.threads[r.thread]?.bot ?? leadOf(state));
          return (
            <li key={r.key} className="plan">
              <button className="plan-main" onClick={open}>
                <strong>
                  {safeText(r.title)}
                  {RAN[r.state] && <span className={`chip ${r.state === "failed" ? "bad" : ""}`}>{RAN[r.state]}</span>}
                </strong>
                <span className="sub">{[formatTime(r.at), safeText(r.text)].filter(Boolean).join(" · ")}</span>
              </button>
            </li>
          );
        })}
      </ul>
    </details>
  );
}

function Ended({ items, go }: { items: Item[]; go: Go }) {
  return (
    <details className="more plan-ended">
      <summary>结束了的 {items.length} 件</summary>
      <ul className="plain plan-list">
        {items.map((i) => (
          <li key={i.id} className="plan off">
            <button className="plan-main" onClick={() => go({ page: "item", id: i.id })}>
              <strong>{safeText(i.title)}</strong>
              <span className="sub">{i.status === "done" ? "办完了" : "不办了"}</span>
            </button>
          </li>
        ))}
      </ul>
    </details>
  );
}
