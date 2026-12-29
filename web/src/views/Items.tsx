import { useState } from "react";
import type { Item, ItemStatus, Plan, Watch } from "../api/types";
import { FieldList, useNow } from "../components/Cards";
import { describeArgs, deviceZone, formatTime, isoToLocalInput, localToIso, modeText, NOTICE_LIMIT, progressText, readDeadline, readRecent, safeText, sourceLabel } from "../state/describe";
import type { Command } from "../state/reducer";
import { itemView, type ItemView, type WaitingOn } from "../state/selectors";
import { useStoreState, type Store } from "../state/store";

const STATUS: Record<ItemStatus, string> = { open: "进行中", paused: "已暂停", done: "已完成", dropped: "已放弃" };
const WAITING: Record<Exclude<WaitingOn, null>, string> = { owner: "你", bot: "DQX 正在处理", outside: "外部（盯梢或定时）" };

/** "明天 09:00" is not worth the code: a date and a time says when. */
export function wakeText(view: ItemView): string {
  if (view.item.status === "paused") return "已暂停，不会唤醒";
  if (view.item.status !== "open") return "已结束，不再唤醒";
  return view.nextWake === null ? "没有设定" : formatTime(view.nextWake);
}

export const isReply = (item: Item): boolean => item.state.kind === "reply";
const REPLY_SHOWN = ["kind", "stage", "deadline", "prompt", "mode", "draft", "outcome", "summary", "checked", "matches", "through", "mail_id", "recent"];

function replyWatch(watches: Record<string, Watch>, item: string): Watch | undefined {
  return watches[item]?.item === item ? watches[item] : Object.values(watches).find((w) => w.item === item);
}

function useReplyWatch(store: Store, item: Item) {
  return useStoreState(store, (s) => replyWatch(s.watches, item.id));
}

function ProgressView({ watch, item }: { watch: Watch | undefined; item: Item }) {
  if (!watch) {
    const checked = typeof item.state.checked === "number" ? item.state.checked : null;
    const through = typeof item.state.through === "number" ? item.state.through : null;
    const matches = typeof item.state.matches === "number" ? item.state.matches : null;
    const live = item.status === "open" || item.status === "paused";
    const recent = readRecent(item.state.recent);
    if (checked === null && through === null && !live && recent.length === 0) return null;
    return (
      <>
      <p className="hint">
        {/* Effective only once watch.added arrives (contract 9.1): an approval or a "yes" is not enough. */}
        {live ? "目前没有在运行的邮件检查（还没生效或已经停了），不会因新邮件提醒你。" : ""}
        {checked !== null ? `共判断过 ${checked} 封新邮件。` : ""}
        {matches !== null ? `其中 ${matches} 封符合条件。` : ""}
        {through !== null ? `最近一次完整检查取样于 ${formatTime(through)}。` : ""}
      </p>
      <RecentMails mails={recent} />
      </>
    );
  }
  const t = progressText(watch.progress);
  return (
    <>
      <ul className={`progress ${t.blocked ? "blocked" : ""}`} aria-label="检查进展">
        {t.lines.map((l) => (
          <li key={l}>{l}</li>
        ))}
      </ul>
      <RecentMails mails={readRecent(watch.progress?.recent)} />
    </>
  );
}

/** The last few judged mails, folded by default. Subjects only, no body; each verdict is what was decided then. */
export function RecentMails({ mails }: { mails: { id: string; subject: string; relevant: boolean }[] }) {
  if (mails.length === 0) return null;
  return (
    <details className="more recent-mails">
      <summary>最近判断过的 {mails.length} 封邮件</summary>
      <p className="hint">只列主题供你核对，是当时的判断，不保证没有判错。</p>
      <ul className="progress" aria-label="最近判断过的邮件">
        {mails.map((m) => (
          <li key={m.id}>
            <strong>{m.relevant ? "当时判为符合" : "当时判为不符合，略过"}</strong>
            {"："}
            <span className="recent-subject">{m.subject ? safeText(m.subject) : "（无主题）"}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}

/** The reply item's deadline, condition, draft and result, in words. */
function ReplyPanel({ store, item, command }: { store: Store; item: Item; command: Command | undefined }) {
  const watch = useReplyWatch(store, item);
  const deadline = readDeadline(item.state.deadline);
  const draft = item.state.draft as { to?: unknown; subject?: unknown; body?: unknown } | undefined;
  const outcome = typeof item.state.outcome === "string" ? item.state.outcome : "";
  const summary = typeof item.state.summary === "string" ? item.state.summary : "";
  const ended = item.status === "done" || item.status === "dropped";
  return (
    <div className="reply-panel">
      <h3 className="reply-h">等一封回信</h3>
      <dl className="item-meta">
        <div>
          <dt>等到</dt>
          <dd>
            {deadline ? (
              <>
                {deadline.wall} <span className="tz">{deadline.offset}</span>
                {deadline.local && <span className="deadline-local">你的设备上是 {deadline.local}</span>}
              </>
            ) : (
              "没有读到截止时间"
            )}
          </dd>
        </div>
        {typeof item.state.prompt === "string" && (
          <div>
            <dt>什么情况提醒你</dt>
            <dd>{safeText(item.state.prompt)}</dd>
          </div>
        )}
        <div>
          <dt>来信时</dt>
          <dd>{modeText(item.state.mode)}</dd>
        </div>
      </dl>
      <p className="hint">{NOTICE_LIMIT}</p>
      {item.status === "paused" && <p className="hint">已暂停：暂停期间不检查邮件，恢复后从原来的位置继续。</p>}
      <ProgressView watch={watch} item={item} />
      {draft && typeof draft.body === "string" && (
        <details className="more" open={!ended}>
          <summary>到期草稿（只存草稿箱，不会发送；来过符合的信就取消，存没存以工具回执为准）</summary>
          <FieldList
            fields={[
              { label: "收件人", value: safeText(String(draft.to ?? "")), long: false },
              { label: "主题", value: safeText(String(draft.subject ?? "")), long: false },
              { label: "正文", value: safeText(draft.body), long: true },
            ]}
          />
        </details>
      )}
      {(outcome || summary) && (
        <p className="reply-result">
          结果：{safeText(summary || outcome)}
        </p>
      )}
      {!ended && <Reschedule key={`${item.revision}:${String(item.state.deadline)}`} store={store} item={item} command={command} />}
    </div>
  );
}

/** Moves the deadline with a datetime-local field, read on this device's clock and sent with its offset. */
function Reschedule({ store, item, command }: { store: Store; item: Item; command: Command | undefined }) {
  const [value, setValue] = useState(() => isoToLocalInput(item.state.deadline));
  const iso = localToIso(value);
  const target = iso ? readDeadline(iso) : null;
  const now = useNow(true);
  const future = target !== null && target.at > now;
  const same = iso !== null && readDeadline(item.state.deadline)?.at === target?.at;
  const busy = command?.phase === "sending" || command?.phase === "accepted";
  return (
    <form
      className="reschedule"
      onSubmit={(e) => {
        e.preventDefault();
        if (iso && future && !same) store.reschedule(item, iso);
      }}
    >
      <label className="reschedule-label" htmlFor={`resched-${item.id}`}>
        改期（只能改到将来）
      </label>
      <input id={`resched-${item.id}`} className="dt-input" type="datetime-local" value={value} onChange={(e) => setValue(e.target.value)} required />
      <p className="hint">
        按你设备的时区 {deviceZone()} 理解
        {target ? `：${target.wall}（${target.offset}），会以 ${iso} 提交，对应的时刻不变` : "。"}
      </p>
      {target && !future && <p className="card-state bad">这个时间已经过去了。</p>}
      <button className="btn btn-outline btn-tall" type="submit" disabled={busy || !iso || !future || same}>
        改到这个时间
      </button>
      <p className="hint">如果事项刚被别处改过，这次不会覆盖，会显示最新的样子再让你决定。</p>
    </form>
  );
}

const DAY = 86400;
/** A due time ends its day at midnight, which would otherwise read as the day after. */
const dueDay = (due: number) => new Date((due - 1) * 1000).toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" });

/** The steps of a long goal. A finished one shows the words the check found, not the bot's account of it. */
export function PlanView({ plan, live }: { plan: Plan; live: boolean }) {
  const now = useNow(true);
  const done = plan.steps.filter((s) => s.status === "done").length;
  return (
    <section className="goal" aria-label="计划">
      <p className="goal-line">
        目标：<strong>{safeText(plan.goal)}</strong>
      </p>
      <progress aria-label="完成的步骤" value={done} max={plan.steps.length} />
      <ol>
        {plan.steps.map((s) => {
          const late = live && s.status === "open" && s.due <= now ? Math.floor((now - s.due) / DAY) + 1 : 0;
          return (
            <li key={s.id} className={s.status === "done" ? "is-done" : late ? "is-late" : ""}>
              <span className="goal-step">{safeText(s.title)}</span>
              <span className="goal-due">{s.status === "done" ? "已核实" : late ? `晚了 ${late} 天` : `${dueDay(s.due)} 前`}</span>
              <span className="sub">
                {s.proof ? `依据${s.proof.from === "owner" ? "你说的" : ""}：「${safeText(s.proof.quote)}」` : `做到这样才算：${safeText(s.done_when)}`}
              </span>
            </li>
          );
        })}
      </ol>
      {live && (
        <p className="hint">
          每 {plan.every} 天查一次，下次 {formatTime(plan.due)}。{plan.missed >= 2 ? `已经连续 ${plan.missed} 次没有进展。` : ""}
        </p>
      )}
    </section>
  );
}

/** Stage, who it waits on, next wake-up and the controls, above the item's own chat. */
export function ItemHead({ store, item, onBack }: { store: Store; item: Item; onBack: () => void }) {
  const state = useStoreState(store, (s) => s);
  const command = state.commands[`item:${item.id}`];
  const view = itemView(state, item);
  const timers = Object.values(state.timers).filter((t) => t.item === item.id);
  const watches = Object.values(state.watches).filter((w) => w.item === item.id);
  const notes = Object.values(state.notifications).filter((n) => n.item === item.id);
  const extra = Object.entries(item.state).filter(([k]) => k !== "stage" && !(isReply(item) && REPLY_SHOWN.includes(k)));
  const { primary, other } = describeArgs(Object.fromEntries(extra));
  const [closing, setClosing] = useState(false);
  const busy = command?.phase === "sending" || command?.phase === "accepted";
  const ended = item.status === "done" || item.status === "dropped";
  return (
    <section className="item-head" aria-label="事项">
      <div className="item-top">
        <button className="link-btn back" onClick={onBack}>
          ← 回到对话
        </button>
        <span className={`chip status-${item.status}`}>{STATUS[item.status]}</span>
        {view.waitingOn === "owner" && <span className="chip chip-awaiting_approval">等你 {view.pending > 0 ? view.pending : ""}</span>}
      </div>
      <h2 className="item-name">{safeText(item.title)}</h2>
      <p className="item-stage-line">
        阶段：<strong>{view.stage ? safeText(view.stage) : "未写"}</strong>
      </p>
      <dl className="item-meta">
        <div>
          <dt>在等</dt>
          <dd>{view.waitingOn ? WAITING[view.waitingOn] : ended ? "已结束" : item.status === "paused" ? "已暂停" : "没有"}</dd>
        </div>
        <div>
          <dt>下次唤醒</dt>
          <dd>{wakeText(view)}</dd>
        </div>
      </dl>
      {isReply(item) && <ReplyPanel store={store} item={item} command={command} />}
      {state.plans[item.id] && <PlanView plan={state.plans[item.id] as Plan} live={!ended} />}
      <details className="more item-details">
        <summary>详情</summary>
        {primary.length + other.length > 0 && <FieldList fields={[...primary, ...other]} />}
        {timers.length + watches.length > 0 && (
          <ul className="wakes">
            {timers.map((t) => (
              <li key={t.id}>定时 · {formatTime(t.due_at)}{t.status !== "armed" ? `（${safeText(t.status)}）` : ""}</li>
            ))}
            {watches.map((w) => (
              <li key={w.id}>盯着 · {sourceLabel(w.source) || "来源"}，每 {Math.max(1, Math.round(w.interval / 60))} 分钟看一次{w.status !== "active" ? `（${safeText(w.status)}）` : ""}</li>
            ))}
            {item.status === "paused" && <li className="muted">事项暂停时，以上不会唤醒。</li>}
          </ul>
        )}
        {notes.length > 0 && (
          <ul className="wakes">
            {notes.map((n) => (
              <li key={n.id}>
                通知 · {safeText(n.title || n.summary)} {n.reaction ? `（${n.reaction === "useful" ? "有用" : n.reaction === "never" ? "这类不再发" : n.reaction === "ignored" ? "没回应" : "没用"}）` : ""}
              </li>
            ))}
          </ul>
        )}
      </details>
      {!ended && (
        <div className="item-actions">
          {!closing && (
            <>
              {item.status === "open" ? (
                <button className="btn btn-outline btn-tall" disabled={busy} onClick={() => store.itemAction(item, "pause")}>
                  暂停
                </button>
              ) : (
                <button className="btn btn-outline btn-tall" disabled={busy} onClick={() => store.itemAction(item, "resume")}>
                  恢复
                </button>
              )}
              <button className="btn btn-outline btn-tall" disabled={busy} onClick={() => setClosing(true)}>
                结束…
              </button>
            </>
          )}
          {closing && (
            <div className="close-box">
              <p>结束后不再唤醒，也不能恢复。已经受理的回合不会被撤回。</p>
              <div className="card-actions wrap">
                <button
                  className="btn btn-primary btn-tall"
                  disabled={busy}
                  onClick={() => (store.itemAction(item, "close", "done"), setClosing(false))}
                >
                  标记完成
                </button>
                <button
                  className="btn btn-deny btn-tall"
                  disabled={busy}
                  onClick={() => (store.itemAction(item, "close", "dropped"), setClosing(false))}
                >
                  放弃这件事
                </button>
                <button className="btn btn-outline btn-tall" onClick={() => setClosing(false)}>
                  先不结束
                </button>
              </div>
            </div>
          )}
        </div>
      )}
      {!ended && !closing && (
        <p className="hint">{item.status === "open" ? "暂停：保留提醒和盯梢设置，暂时不唤醒；恢复后补一次。" : "恢复后会补一次唤醒。"}</p>
      )}
      <ItemCommand command={command} />
    </section>
  );
}

function ItemCommand({ command }: { command: Command | undefined }) {
  if (!command) return null;
  if (command.phase === "sending") return <p className="card-state" role="status">正在提交…</p>;
  if (command.phase === "accepted") return <p className="card-state" role="status">已提交，等事项更新。</p>;
  return (
    <p className="card-state bad" role="alert">
      {command.message}
    </p>
  );
}
