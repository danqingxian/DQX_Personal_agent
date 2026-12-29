import { useEffect, useState } from "react";
import type { Answer, Interaction, Item, Notification, Reaction } from "../api/types";
import { actionOf, askOf, choicesOf, describeArgs, hostOf, modeText, NOTICE_LIMIT, readDeadline, remaining, replyPlan, watchPlan, weekdayName, safeText, sourceLabel, whyAsked, type Field } from "../state/describe";
import { labelOf } from "../crew";
import type { Command } from "../state/reducer";
import type { Store } from "../state/store";
import type { ToolCall } from "../state/selectors";
import { desktopAction, desktopKind, isCode } from "../state/desktop";

/** Seconds since the epoch, ticking once a second while something shows a countdown. */
export function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(timer);
  }, [active]);
  return now;
}

/** Arguments as plain text. Long bodies scroll inside their own box so the buttons below stay in reach. */
export function FieldList({ fields }: { fields: Field[] }) {
  return (
    <dl className="fields">
      {fields.map((f, i) => (
        <div className={`field ${f.long ? "long" : ""}`} key={`${f.label}${i}`}>
          <dt>{f.label}</dt>
          <dd>{f.long ? <pre className="field-pre">{f.value}</pre> : f.value}</dd>
        </div>
      ))}
    </dl>
  );
}

const REVISE: Record<string, string> = { pause: "暂停检查", resume: "恢复检查", stop: "停止这件事", reschedule: "改截止时间" };
const REPLY_KEYS = ["title", "prompt", "deadline", "mode", "weekday", "every_s", "draft_to", "draft_subject", "draft_body"];

/** A day, weekday and zone, not an ISO string. */
export function DeadlineView({ iso, weekday }: { iso: unknown; weekday?: unknown }) {
  const d = readDeadline(iso);
  const asked = weekdayName(weekday);
  if (!d) return <p className="notice warn">截止时间的格式看不懂（{safeText(String(iso ?? "没写"))}），先别批准。</p>;
  const same = asked === weekdayName(d.weekday);
  return (
    <div className="deadline">
      <p className="deadline-main">
        {d.wall}
        <span className="tz">{d.offset}</span>
      </p>
      {d.local && <p className="deadline-local">换成你设备的时间：{d.local}</p>}
      {asked && <p className={`hint ${same ? "" : "bad"}`}>要求的星期：{asked}{same ? "，与上面的日期一致" : "，与上面的日期不一致，请核对"}</p>}
    </div>
  );
}

function TrackReply({ args }: { args: Record<string, unknown> }) {
  const p = replyPlan(args);
  const now = useNow(true);
  const rest = describeArgs(Object.fromEntries(Object.entries(args).filter(([k]) => !REPLY_KEYS.includes(k)))).primary;
  return (
    <div className="reply-plan">
      <p className="reply-line"><span className="k">事项</span>{p.title || "（没写标题）"}</p>
      <p className="reply-line"><span className="k">什么情况提醒你</span>{p.prompt || "（没写条件）"}</p>
      <p className="reply-line"><span className="k">来信时</span>{modeText(args.mode)}{p.draft ? "。只要来了一封符合的信，到期草稿就取消" : ""}</p>
      <div className="reply-line"><span className="k">等到哪天</span><DeadlineView iso={args.deadline} weekday={args.weekday} /></div>
      {p.every && <p className="reply-line"><span className="k">检查频率</span>{p.every}一次，只看开始后进入收件箱的新邮件</p>}
      {p.deadline && p.deadline.at <= now && <p className="notice warn">这个截止时间已经过去了，请核对。</p>}
      <p className="reply-line">
        <span className="k">到期还没来</span>
        到期先重新检查一遍；查完确认没有才{p.draft ? "提醒你，再按下面的原文保存一份草稿" : "提醒你，不保存草稿"}。查不全时先告诉你仍待核实，继续检查{p.draft ? "，暂不存草稿" : ""}
      </p>
      {p.draft && (
        <div className="draft">
          <p className="draft-note">草稿全文（只存进草稿箱，<strong>不会发送</strong>，也没有发信权限）</p>
          <FieldList
            fields={[
              { label: "收件人", value: p.draft.to, long: false },
              { label: "主题", value: p.draft.subject, long: false },
              { label: "正文", value: p.draft.body, long: true },
            ]}
          />
        </div>
      )}
      {p.draftPartial && <p className="notice warn">草稿信息不完整（收件人、主题、正文要成组给出），这里无法给你看全文。想要草稿，请拒绝后让 DQX 补全。</p>}
      {rest.length > 0 && <FieldList fields={rest} />}
      <p className="notice">{NOTICE_LIMIT}</p>
      <p className="notice">批准后<strong>还没有生效</strong>，要等「事项」里出现这件事、开始检查才算。在聊天里打字说同意不算批准，只能点这里的按钮。</p>
    </div>
  );
}

const WATCH_KEYS = ["kind", "prompt", "every_s", "url", "tool", "arguments"];

/** A plain watch: what, how often, from where. It has no deadline and no draft, whatever the chat said. */
function WatchAdd({ args }: { args: Record<string, unknown> }) {
  const w = watchPlan(args);
  const rest = describeArgs(Object.fromEntries(Object.entries(args).filter(([k]) => !WATCH_KEYS.includes(k))));
  return (
    <div className="reply-plan">
      <p className="reply-line"><span className="k">盯什么</span>{w.kind}</p>
      <p className="reply-line"><span className="k">什么情况提醒你</span>{w.prompt || "（没写条件）"}</p>
      <p className="reply-line"><span className="k">检查频率</span>{w.every}一次</p>
      <p className="reply-line"><span className="k">来源</span>{w.source}</p>
      {rest.primary.length + rest.other.length > 0 && <FieldList fields={[...rest.primary, ...rest.other]} />}
      <p className="notice warn">这只是持续盯着，<strong>没有截止时间，也不会到点提醒或存草稿</strong>；聊天里说的“到点”不会因此生效。要等到某天，请让 DQX 改用“等一封回信”。</p>
      <p className="notice">{NOTICE_LIMIT}</p>
      <p className="notice">批准后<strong>还没有生效</strong>：要等它出现在正在盯的列表里才算。</p>
    </div>
  );
}

function ReviseReply({ args, target }: { args: Record<string, unknown>; target: Item | null }) {
  const action = typeof args.action === "string" ? args.action : "";
  const now = target ? readDeadline(target.state.deadline) : null;
  return (
    <div className="reply-plan">
      <p className="reply-line"><span className="k">事项</span>{target ? safeText(target.title) : "（这个页面还没看到这件事）"}</p>
      <p className="reply-line"><span className="k">要做</span>{REVISE[action] ?? `未知操作 ${safeText(action)}`}</p>
      {action === "reschedule" && <div className="reply-line"><span className="k">改到</span><DeadlineView iso={args.deadline} weekday={args.weekday} /></div>}
      {action === "reschedule" && now && <p className="hint">现在是：{now.wall}（{now.offset}）</p>}
      <p className="notice">批准后<strong>还没有生效</strong>，以事项更新为准；事项若已被别处改过，这次不会覆盖。</p>
    </div>
  );
}

/** A hand-out in words: the server's name for a bot the owner made means nothing to the owner. */
function delegateArgs({ to, task, wait, ...rest }: Record<string, unknown>): Record<string, unknown> {
  return { 交给: typeof to === "string" ? labelOf(to) : to, 交代的事: task, 之后: wait === true ? "等它办完再往下" : "不等它，先往下做", ...rest };
}

function Args({ args, open = false }: { args: Record<string, unknown>; open?: boolean }) {
  const { primary, other } = describeArgs(args);
  return (
    <>
      <FieldList fields={primary} />
      {other.length > 0 && (
        <details className="more" open={open}>
          <summary>其他 {other.length} 项</summary>
          <FieldList fields={other} />
        </details>
      )}
    </>
  );
}

const TOOL_STATE: Record<ToolCall["state"], string> = {
  PENDING: "排队",
  AWAITING_APPROVAL: "待确认",
  RUNNING: "执行中",
  SUCCEEDED: "完成",
  FAILED: "出错",
  DENIED: "已拒绝",
  UNKNOWN: "结果不明",
  WAITING: "等回执",
  NONE: "没有结果",
};

function toolLabel(call: ToolCall): string {
  if (call.closed === "expired") return "过期没答，没有做";
  if (call.closed === "deny" && call.state !== "RUNNING") return "你拒绝了";
  if (call.closed === "approve" && call.state === "RUNNING") return "已批准，执行中";
  return TOOL_STATE[call.state];
}

const BUSY = new Set<ToolCall["state"]>(["PENDING", "AWAITING_APPROVAL", "RUNNING", "UNKNOWN", "WAITING"]);

const str = (v: unknown) => (typeof v === "string" ? safeText(v) : "");
function CodeStep({ args }: { args: Record<string, unknown> }) {
  const text = str(args.text);
  const action = desktopKind(args);
  return (
    <div className="code-step">
      {typeof args.project === "string" && <p className="code-meta">项目 · {str(args.project)}</p>}
      {(action === "run" || action === "serve") && <pre className="code-line" aria-label="命令">{str(args.command)}</pre>}
      {action === "install" && <p className="code-meta">{str(args.manager) || "包管理器"} · <code>{str(args.packages)}</code></p>}
      {(action === "write" || action === "preview") && <p className="code-meta"><code>{str(args.path)}</code></p>}
      {action === "write" && text && (
        <details className="code-body">
          <summary>查看写入内容（{text.split("\n").length} 行）</summary>
          <pre className="field-pre">{text}</pre>
        </details>
      )}
    </div>
  );
}

function PastFrame({ store, source }: { store: Store; source: string }) {
  const [image, setImage] = useState("");
  const [state, setState] = useState<"ready" | "busy" | "failed">("ready");
  const match = /^dqx-frame:(\d+):(\d+)$/.exec(source);
  if (!match) return <Result text={source} error={false} />;
  async function load() {
    if (!match) return;
    setState("busy");
    try {
      const frame = await store.call<{ image: string }>("GET", `/sessions/${encodeURIComponent(store.session)}/frames/${match[1]}/${match[2]}`);
      setImage(frame.image);
      setState("ready");
    } catch {
      setState("failed");
    }
  }
  if (image) return <img width="100%" src={image} alt="这次操作后的画面" />;
  return <button className="link-btn" disabled={state === "busy"} onClick={() => void load()}>
    {state === "busy" ? "正在读取画面…" : state === "failed" ? "读取失败，重试" : "查看当时画面"}
  </button>;
}

function ToolResult({ call, store }: { call: ToolCall; store: Store | undefined }) {
  const { result, args, name } = call;
  // Refusal and expiry are already shown in the state chip.
  if (!result || call.state === "DENIED") return null;
  if (store && result.content.startsWith("dqx-frame:")) return <PastFrame store={store} source={result.content} />;
  if (name === "cloud_desktop" && result.content.startsWith("data:image/png;base64,")) {
    return <img width="100%" loading="lazy" src={result.content} alt="这次操作后的云桌面" />;
  }
  const terminal = name === "cloud_desktop" && (args.action === "run" || args.action === "install");
  return <Result text={result.content} error={result.is_error} label={terminal ? "终端输出" : undefined} />;
}

/** The tools one reply used, folded into a line; open while any is unfinished. */
export function ToolGroup({ calls, store }: { calls: ToolCall[]; store?: Store }) {
  const busy = calls.some((c) => BUSY.has(c.state));
  const desktop = calls.every((call) => call.name === "cloud_desktop") ? calls[calls.length - 1] : null;
  return (
    <details className="tools" open={!desktop && busy}>
      <summary>
        {desktop ? <>
          <span className="tools-title">云电脑 · {calls.length} 步</span>
          <span className="tools-names" aria-live="polite">{desktop.state === "RUNNING" ? "正在" : ""}{desktopAction(desktop)}{desktop.result?.is_error ? "未完成" : busy ? "…" : ""}</span>
        </> : <>
          <span className="tools-title">用了 {calls.length} 个工具</span>
          <span className="tools-names">{calls.map((c) => actionOf(c.name)).join("、")}</span>
        </>}
      </summary>
      <ul className="tool-list">
        {calls.map((c) => (
          <li className={`tool tool-${c.state.toLowerCase()}`} key={c.key}>
            <div className="tool-head">
              <span className="tool-action">{c.name === "cloud_desktop" ? desktopAction(c) : actionOf(c.name)}</span>
              {c.name !== "cloud_desktop" && <code className="tool-name">{c.name}</code>}
              <span className={`chip chip-${c.state.toLowerCase()}`}>{toolLabel(c)}</span>
            </div>
            {c.name === "cloud_desktop" && isCode(c.args) ? <CodeStep args={c.args} /> : <Args args={c.args} />}
            <ToolResult call={c} store={store} />
          </li>
        ))}
      </ul>
    </details>
  );
}

const PREVIEW = 400;

function Result({ text, error, label: named }: { text: string; error: boolean; label?: string | undefined }) {
  const safe = safeText(text);
  const label = error ? "出错信息" : named ?? "结果";
  if (safe.length <= PREVIEW) {
    return (
      <div className="result">
        <span className="result-label">{label}</span>
        <pre className="field-pre">{safe}</pre>
      </div>
    );
  }
  return (
    <details className="result">
      <summary>
        {label}（共 {safe.length} 字，点开看全文）
      </summary>
      <pre className="field-pre">{safe}</pre>
    </details>
  );
}

export interface CardProps {
  card: Interaction;
  command: Command | undefined;
  /** The item this card's thread belongs to. */
  item: Item | null;
  /** The item a revise_reply call names, when this page knows it. */
  target?: Item | null;
  /** Shown when the card comes from a thread other than the one on screen. */
  onOpen?: () => void;
  onAnswer: (card: Interaction, answer: Answer) => void;
  /** Refuses the card and says what to change instead. */
  onRevise?: (card: Interaction, text: string) => Promise<boolean>;
  onStop: (turn: string) => void;
}

/** What each kind of card is called and says it is waiting for. */
const TITLE: Record<string, string> = {
  approval: "待确认",
  reconcile: "结果不明，等你核实",
  delegation: "委派中",
  handoff: "需要你接管浏览器",
};

/** What a card asks, in one line. */
export function InteractionTitle({ card }: { card: Interaction }) {
  const { name, arguments: args = {} } = card.prompt;
  if (card.kind === "approval") return <strong>{askOf(name, args)}</strong>;
  if (card.kind === "reconcile") return <strong>{actionOf(name)}，办成了没有？</strong>;
  if (card.kind === "delegation") return <strong>等 {safeText(name)} 做完</strong>;
  if (card.kind === "handoff") return <strong>请你接管浏览器</strong>;
  return <strong>{actionOf(name)}</strong>;
}

export function InteractionCard({ card, command, item, target, onOpen, onAnswer, onRevise, onStop }: CardProps) {
  const now = useNow(card.deadline !== null);
  const left = remaining(card.deadline, now);
  const { name, arguments: args = {}, policy, chain } = card.prompt;
  const url = typeof args.url === "string" ? hostOf(args.url) : null;
  const where = item ? `事项「${safeText(item.title)}」` : chain && chain.length > 1 ? `子任务 ${chain.map(safeText).join(" → ")}` : null;
  return (
    <section className={`card card-${card.kind}`} aria-label={TITLE[card.kind] ?? "需要你看一眼"}>
      <header className="card-head">
        <span className="card-tag">{TITLE[card.kind] ?? "需要你看一眼"}</span>
        {where && (
          <span className="card-where">
            {chain && chain.length > 1 && !item ? `${safeText(labelOf(chain[chain.length - 1] ?? ""))} 替 ${safeText(labelOf(chain[0] ?? ""))} 在问` : where}
            {onOpen && (
              <>
                {" · "}
                <button className="link-btn" onClick={onOpen}>
                  去看看
                </button>
              </>
            )}
          </span>
        )}
      </header>
      <h3 className="card-title">
        <InteractionTitle card={card} />
      </h3>
      {card.kind !== "delegation" && card.kind !== "handoff" && name === "track_reply" && <TrackReply args={args} />}
      {card.kind !== "delegation" && card.kind !== "handoff" && name === "revise_reply" && <ReviseReply args={args} target={target ?? null} />}
      {card.kind !== "delegation" && card.kind !== "handoff" && name === "watch_add" && <WatchAdd args={args} />}
      {card.kind !== "delegation" && card.kind !== "handoff" && name !== "track_reply" && name !== "revise_reply" && name !== "watch_add" && name !== "cloud_desktop" && <Args args={name === "delegate" ? delegateArgs(args) : args} open={name !== "browser_steps"} />}
      {name === "cloud_desktop" && args.action !== "present" && <>
        {typeof args.effect === "string" && <p className="notice">DQX 预计会执行以下操作</p>}
        {typeof args.effect === "string" && <p>{safeText(args.effect)}</p>}
        {typeof args.url === "string" && <p className="notice">{safeText(args.url)}</p>}
        {isCode(args) ? <CodeStep args={args} /> : typeof args.text === "string" && <pre className="tool-output">{safeText(args.text)}</pre>}
        {typeof args.x === "number" && typeof args.y === "number" && <p className="sub">屏幕位置 · {args.x}, {args.y}</p>}
        <details className="more"><summary>查看完整操作</summary><Args args={args} open /></details>
      </>}
      {name === "mail_save_draft" && (
        <p className="notice">
          只保存到草稿箱，<strong>不会发送</strong>。发不发由你自己在邮箱里决定。
        </p>
      )}
      {url && <p className="card-host">将访问：<strong>{safeText(url)}</strong></p>}
      {name === "cloud_desktop" && args.action === "present" && <>
        <p>保存到云电脑的 /work 文件夹，并在浏览器中打开。</p>
        <details><summary>查看 HTML 内容</summary><pre className="field-pre">{String(args.text)}</pre></details>
      </>}
      {card.prompt.target && <p className="card-host">页面上的：<strong>{safeText(card.prompt.target).split("\n").map((line, n) => <span className="card-step" key={n}>{line}</span>)}</strong></p>}
      {card.kind === "approval" && <p className="card-why">{name === "cloud_desktop"
        ? args.action === "confirm_click" || args.action === "double_click" ? "这次点击可能提交或修改内容。请核对当前画面和操作对象。" :
          args.action === "open_url" || args.action === "click" ? "这个链接可能涉及账号或私密信息，请确认访问目标。" :
          args.action === "install" ? "这次对话涉及私密信息。安装时会向公共软件仓库发送包名和版本，请核对。" :
          "按键或输入可能执行命令，或把内容提交给当前应用。请核对前台窗口。"
        : <>为什么问你 · {whyAsked(policy, card.kind)}</>}</p>}
      {card.kind === "reconcile" && (
        <p className="card-why">
          发生了什么：{whyAsked(policy, card.kind)}
          <br />
          你可以：先去核实（看看已发送、已创建的东西）。确认没发生，选“没发生”，我会再试一次；拿不准就先不选，卡会留着。
        </p>
      )}
      {card.kind === "handoff" && (
        <p className="card-why">
          {card.prompt.reason ? safeText(card.prompt.reason) : "需要你亲自操作浏览器。"}
        </p>
      )}
      {card.kind === "delegation" && <p className="card-why">子任务还在做，做完会自动继续。这里不用你答复。</p>}
      {!["approval", "reconcile", "delegation", "handoff"].includes(card.kind) && (
        <p className="card-why">这个版本不认识这种请求（{safeText(card.kind)}），不能在这里答复。可以停止这件事。</p>
      )}
      {left && card.kind !== "delegation" && (
        <p className={`card-left ${left.over ? "over" : ""}`} role="timer">
          {left.text}
        </p>
      )}
      <Actions card={card} command={command} onAnswer={onAnswer} {...(onRevise ? { onRevise } : {})} onStop={onStop} />
    </section>
  );
}

function Actions({ card, command, onAnswer, onRevise, onStop }: Pick<CardProps, "card" | "command" | "onAnswer" | "onRevise" | "onStop">) {
  const [note, setNote] = useState("");
  const [change, setChange] = useState<string | null>(null);
  const [sending, setSending] = useState<"no" | "yes" | "failed">("no");
  const phase = command?.phase;
  const picked = command ? (JSON.parse(command.payload) as Answer).decision : null;
  const locked = phase === "sending" || phase === "accepted" || phase === "conflict";
  const ask = (decision: Answer["decision"]) => onAnswer(card, { decision, ...(note.trim() ? { note: note.trim() } : {}) });
  if (card.kind === "delegation") return null;
  if (card.kind !== "approval" && card.kind !== "reconcile") {
    return (
      <div className="card-actions">
        {card.kind === "handoff" && (
          <a className="btn btn-primary btn-tall" href={`#/browser/${encodeURIComponent(card.id)}`}>
            接管浏览器
          </a>
        )}
        <button className="btn btn-outline btn-tall" onClick={() => onStop(card.turn)}>
          停止这件事
        </button>
      </div>
    );
  }
  const { yes, no } = choicesOf(card.prompt.name);
  const options: [Answer["decision"], string, string][] =
    card.kind === "approval"
      ? [
          ["approve", yes, "btn-primary"],
          ["deny", no, "btn-quiet"],
        ]
      : [
          ["did_not_happen", "没发生，可以重试", "btn-outline"],
          ["happened", "已经发生了", "btn-soft"],
        ];
  const said = options.find(([decision]) => decision === picked)?.[1] ?? "";
  if (change !== null && !command) {
    return (
      <form
        className="revise"
        onSubmit={(e) => {
          e.preventDefault();
          if (!change.trim() || !onRevise) return;
          setSending("yes");
          void onRevise(card, change.trim()).then((ok) => setSending(ok ? "no" : "failed"));
        }}
      >
        <textarea className="card-note" aria-label="哪里要改" placeholder="哪里要改？比如：语气再客气一点，改约下周一" rows={2} maxLength={1000} autoFocus value={change} onChange={(e) => setChange(e.target.value)} />
        {sending === "failed" ? (
          <p className="card-state bad" role="alert">
            没送到，这张卡没动。到对话里点“重发”。
          </p>
        ) : (
          <p className="sub">这次先不做，改好了再来问你。</p>
        )}
        <div className="card-actions">
          <button className="btn btn-primary btn-tall" disabled={!change.trim() || sending !== "no"}>
            {sending === "yes" ? "正在告诉它…" : "照这个改"}
          </button>
          <button type="button" className="btn btn-quiet btn-tall" onClick={() => setChange(null)}>
            算了
          </button>
        </div>
      </form>
    );
  }
  return (
    <>
      {card.kind === "reconcile" && !locked && (
        <input
          className="card-note"
          aria-label="补充说明（可选）"
          placeholder="补充一句（可选）"
          value={note}
          maxLength={500}
          onChange={(e) => setNote(e.target.value)}
        />
      )}
      <div className="card-actions">
        {options.map(([decision, label, style]) => (
          <button
            key={decision}
            className={`btn btn-tall ${style}`}
            disabled={locked}
            aria-pressed={picked === decision && locked}
            onClick={() => ask(decision)}
          >
            {phase === "failed" && picked === decision ? `重试：${label}` : label}
          </button>
        ))}
        {card.kind === "approval" && onRevise && !command && (
          <button className="btn btn-soft btn-tall revise-btn" onClick={() => setChange("")}>
            改一改
          </button>
        )}
      </div>
      {phase === "sending" && <p className="card-state" role="status">正在提交「{said}」…网络不好时会自动重试，不会重复提交。</p>}
      {phase === "accepted" && (
        <p className="card-state" role="status">
          已收到「{said}」，等结果。这只表示提交成功，还不是做完了。
        </p>
      )}
      {phase === "failed" && <p className="card-state bad" role="alert">{command?.message}</p>}
      {phase === "conflict" && <p className="card-state bad" role="alert">{command?.message}</p>}
    </>
  );
}

/** The stop button of a Turn, with what happened to the last press. */
export function StopNote({ command }: { command: Command | undefined }) {
  if (!command) return null;
  if (command.phase === "sending") return <span className="bubble-note" role="status">正在停止…</span>;
  if (command.phase === "accepted") return <span className="bubble-note" role="status">已请求停止，已经开始的步骤仍会走完</span>;
  return <span className="bubble-note bad" role="alert">{command.message}</span>;
}

const REACTIONS: [Reaction, string][] = [
  ["useful", "有用"],
  ["not_useful", "没用"],
  ["never", "这类以后别发"],
];

const REACTED: Record<string, string> = {
  useful: "已记录：有用",
  not_useful: "已记录：没用",
  never: "已记录：这类以后不发",
  ignored: "没有回应，已记为忽略",
};

const ITEM_STATUS: Record<string, string> = { open: "进行中", paused: "已暂停", done: "已结束", dropped: "已放弃" };

/** The item's latest state under a notification: the note says what was true then; this says what is true now. It is not a new delivery. */
function ItemNow({ item }: { item: Item }) {
  const stage = typeof item.state?.stage === "string" ? item.state.stage.trim() : "";
  const status = ITEM_STATUS[item.status] ?? "";
  if (!stage && !status) return null;
  return (
    <p className="notice-now" aria-label="事项最新进度">
      上面是当时的消息。事项最新：{status}
      {status && stage ? " · " : ""}
      {stage && safeText(stage)}
    </p>
  );
}

/** A message the bot sent on its own, with a reason it came now and three ways to answer. */
export function NotificationCard({
  note,
  why,
  item,
  command,
  onReact,
  onOpen,
  newer = false,
}: {
  note: Notification;
  why: string | null;
  /** A later notification about the same item exists. */
  newer?: boolean;
  item: Item | null;
  command: Command | undefined;
  onReact: (reaction: Reaction) => void;
  onOpen?: () => void;
}) {
  const locked = command !== undefined && command.phase !== "failed";
  const picked = command?.payload ?? null;
  return (
    <section className="card card-notice" aria-label="主动消息">
      <header className="card-head">
        <span className="card-tag calm">DQX 主动告诉你</span>
        <span className="card-where">
          {item ? `事项「${safeText(item.title)}」` : sourceLabel(note.source)}
          {onOpen && item && (
            <>
              {" · "}
              <button className="link-btn" onClick={onOpen}>
                去看看
              </button>
            </>
          )}
        </span>
      </header>
      {newer && <p className="notice-newer" role="note">这件事还有更新的消息，请一起看</p>}
      {note.title && <h3 className="card-title">{safeText(note.title)}</h3>}
      <p className="notice-summary">{safeText(note.summary)}</p>
      {item && <ItemNow item={item} />}
      {why && <p className="card-why">为什么现在发：{safeText(why)}</p>}
      {note.reaction ? (
        <p className="card-state" role="status">{REACTED[note.reaction] ?? "已记录"}</p>
      ) : (
        <>
          <div className="card-actions wrap">
            {REACTIONS.map(([reaction, label]) => (
              <button key={reaction} className="btn btn-outline btn-tall" disabled={locked} aria-pressed={locked && picked === reaction} onClick={() => onReact(reaction)}>
                {label}
              </button>
            ))}
          </div>
          {command?.phase === "sending" && <p className="card-state" role="status">正在提交…</p>}
          {command?.phase === "accepted" && <p className="card-state" role="status">已提交，等确认。</p>}
          {(command?.phase === "failed" || command?.phase === "conflict") && <p className="card-state bad" role="alert">{command.message}</p>}
        </>
      )}
    </section>
  );
}
