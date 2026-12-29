import { memo, useCallback, useEffect, useMemo, useState } from "react";
import type { Interaction } from "../api/types";
import { InteractionCard, StopNote, ToolGroup } from "../components/Cards";
import { Composer } from "../components/Composer";
import { Icon } from "../components/Icon";
import { Markdown, hasBlocks } from "../components/Markdown";
import { Face } from "../components/Face";
import { Handout } from "../components/Jobs";
import { TraceLink } from "../components/Trace";
import type { Origin } from "../api/types";
import {
  activity,
  attention,
  chatRows,
  itemOfThread,
  stoppable,
  taskTitle,
  waitingElsewhere,
  type Activity,
  type Row,
} from "../state/selectors";
import { asksOf, lastIdOf, leadOf } from "../state/conversations";
import { safeText } from "../state/describe";
import { markRead } from "../state/read";
import { useConnection, useStoreState, type Connection, type Store } from "../state/store";
import { CloudDesk } from "./CloudDesk";
import { useStick } from "./stick";

// Said without naming the bot: the same line shows in DQX's chat and in a helper's.
const WOKEN_BY: Record<Exclude<Origin, "owner">, string> = {
  timer: "定时任务到点",
  watch: "盯的东西有变化",
  group: "群聊里叫到",
  item: "事项有动静",
  delegate: "手下的 bot 交回结果",
};

interface ChatProps {
  store: Store;
  thread: string;
  name: string;
  /** Whose portrait goes beside the replies; null for the main bot. */
  bot?: string | null;
  /** The chat in 消息 this is, for what the owner has read and what waits for them. */
  chat?: string;
  /** Opens the cards that wait for the owner. */
  onAsks?: () => void;
  placeholder?: string;
  /** Goes under the title bar: an item's stage and controls. */
  head?: React.ReactNode;
  /** The main chat also says when a card in another thread needs the owner, and leads there. */
  onWaiting?: () => void;
  /** Opens the thread list on narrow screens. */
  onMenu?: () => void;
  /** Set when the thread no longer takes messages. */
  closedNote?: string;
  /** A helper's other threads (its items, timers, work handed to it), shown in its chat with their task's name. */
  also?: readonly string[];
  /** Opens 定时任务, from the line a reply leaves when it sets one up. */
  onSchedule?: () => void;
  /** Where a merged thread's task lives (an item's page, 定时任务), so a reply to it has a home. */
  onTask?: (thread: string) => (() => void) | undefined;
}

/** From a helper's other threads, the chat shows only cards and results; the rest stays where the work ran. */
const MERGED = new Set<Row["kind"]>(["card", "waiting", "assistant", "failed", "system"]);

const NONE: readonly string[] = [];

export function Chat({ store, thread, name, bot = null, chat, onAsks, placeholder, head, onWaiting, onMenu, closedNote, also = NONE, onSchedule, onTask }: ChatProps) {
  const state = useStoreState(store, (s) => s);
  const connection = useConnection(store);
  // Which thread each row came from, so a run from another thread gets its task's name above it.
  const from = useMemo(() => {
    const of = new Map<string, string>();
    for (const m of state.messages) of.set(m.turn, m.thread);
    for (const t of Object.values(state.turns)) of.set(t.id, t.thread);
    return of;
  }, [state.messages, state.turns]);
  const rows = useMemo(() => {
    const where = (r: Row) => ("turn" in r && r.turn ? (from.get(r.turn) ?? thread) : thread);
    return chatRows(state, thread, also)
      .map((r) => ({ row: r, source: where(r) }))
      .filter(({ row, source }) => source === thread || MERGED.has(row.kind));
  }, [state, thread, also, from]);
  const sourceOf = (i: number): string => rows[i]?.source ?? thread;
  const doing = activity(state, thread);
  const busyElsewhere = doing === "idle" ? also.find((t) => activity(state, t) !== "idle") : undefined;
  const asks = chat ? asksOf(state, chat).length : 0;
  useRead(store, chat);
  const live = stoppable(state, thread);
  const nextBot = bot ?? state.threads[thread]?.bot ?? leadOf(state);
  const codex = chat && !live && state.bots.find((b) => b.name === nextBot)?.harness === "codex";
  const resend = useCallback((id: string) => store.resend(id), [store]);
  const answer = useCallback((card: Interaction, a: Parameters<Store["respond"]>[1]) => store.respond(card, a), [store]);
  const revise = useCallback((card: Interaction, text: string) => store.revise(card, text), [store]);
  const stop = useCallback((turn: string) => store.stop(turn), [store]);
  const { ref: scroller, onScroll } = useStick(rows);

  const model = thread === "main" && state.bots.find((b) => b.name === nextBot && b.harness !== "codex" && b.tools.includes("cloud_desktop"))?.model;
  const [watch, setWatch] = useState(() => location.hash.endsWith("?desktop"));
  const desktopSteps = live ? rows.flatMap(({row}) => row.kind === "tools" && row.turn === live.id
    ? row.calls.filter((c) => c.name === "cloud_desktop") : []) : [];
  const driving = live && desktopSteps.length ? live.id : null;
  const [openedFor, setOpenedFor] = useState<string | null>(null);
  if (driving && driving !== openedFor) {
    setOpenedFor(driving);
    setWatch(true);
  }
  const side = model && watch;
  const [history, showHistory] = useState(false);
  const focus = side && !history ? rows.findLast(({ row, source }) => source === thread && row.kind === "user" && row.turn)?.row : undefined;
  const first = focus && "turn" in focus ? rows.findIndex(({ row }) => "turn" in row && row.turn === focus.turn) : 0;
  return (
    <>
    <main className="chat">
      <header className="chat-head">
        {onMenu && (
          <button className="icon-btn menu-btn" onClick={onMenu} aria-label={`打开列表，${attention(state)} 件事等你`}>
            <Icon name="panel" size={20} />
            {attention(state) > 0 && <span className="menu-badge">{attention(state)}</span>}
          </button>
        )}
        <Face bot={bot} size={40} />
        <div className="chat-title">
          <div className="chat-name">{name}</div>
          {live?.wait?.on === "desktop:owner" ? <div className="chat-sub amber">已暂停</div> : <Status asks={asks} onAsks={onAsks} doing={doing} elsewhere={busyElsewhere ? taskTitle(state, busyElsewhere) : ""} connection={connection} />}
        </div>
        {model && <button className="btn cloud-switch" aria-expanded={watch} onClick={() => setWatch(!watch)}>
          <Icon name="monitor" size={17} />{watch ? "收起桌面" : "云电脑"}
        </button>}
      </header>
      {head}
      <ConnectionBanner connection={connection} />
      {onWaiting && <Elsewhere count={waitingElsewhere(state, thread, also).length} onOpen={onWaiting} />}
      <div className="messages" ref={scroller} onScroll={onScroll}>
        <div className="messages-inner">
          {rows.length === 0 && connection === "connecting" && (
            <div className="chat-loading" role="status">
              <span>正在同步聊天记录…</span>
              <i aria-hidden="true" /><i aria-hidden="true" /><i aria-hidden="true" />
            </div>
          )}
          {rows.length === 0 && connection === "live" && <Empty bot={bot} item={itemOfThread(state, thread) !== null} />}
          {first > 0 && <button className="cloud-history" onClick={() => showHistory(true)}>查看之前的对话</button>}
          {rows.map(({ row, source }, i) => {
            if (i < first && row.kind !== "card") return null;
            const fresh = i === 0 || sourceOf(i - 1) !== source;
            const start = startsTurn(rows.map((r) => r.row), i) || fresh;
            const opens = source !== thread && fresh ? onTask?.(source) : undefined;
            const label = source !== thread && fresh ? (
              <div key={`l${row.key}`} className="row task-tag">
                {opens ? (
                  <button onClick={opens}>{taskTitle(state, source)} ›</button>
                ) : (
                  <span>{taskTitle(state, source)}</span>
                )}
              </div>
            ) : null;
            const body =
              row.kind === "card" ? (
                <CardRow key={row.key} store={store} card={row.card} turn={start} onAnswer={answer} onRevise={revise} onStop={stop} />
              ) : row.kind === "foot" ? (
                <div key={row.key} className="row foot">
                  <TraceLink store={store} turn={row.turn} from={row.from} />
                </div>
              ) : row.kind === "system" ? (
                <div key={row.key} className="row sys">
                  {onSchedule ? (
                    <button className="sys-line" onClick={onSchedule}>
                      {row.text} ›
                    </button>
                  ) : (
                    <span className="sys-line">{row.text}</span>
                  )}
                </div>
              ) : (
                <ChatRow store={store} key={row.key} row={row} face={bot} turnStart={start} onResend={resend} />
              );
            return label ? [label, body] : body;
          })}
        </div>
      </div>
      {codex && <p className="codex-context">接下来由 Mac 上的 Codex 处理。它看不到切换期间留在 DQX 的对话，请写明最新要求。</p>}
      <Composer
        onSend={(text) => store.send(text, thread)}
        placeholder={placeholder ?? (thread === "main" ? "Hey DQX，……" : `说说「${name}」`)}
        {...(live ? { onStop: () => store.stop(live.id), stopNote: <StopNote command={state.commands[`cancel:${live.id}`]} /> } : {})}
        {...(closedNote ? { closedNote } : {})}
      />
    </main>
    {side && <CloudDesk store={store} model={model} steps={desktopSteps} />}
    </>
  );
}

function CardRow({
  store,
  card,
  turn,
  onAnswer,
  onRevise,
  onStop,
}: {
  store: Store;
  card: Interaction;
  turn: boolean;
  onAnswer: (card: Interaction, answer: Parameters<Store["respond"]>[1]) => void;
  onRevise: (card: Interaction, text: string) => Promise<boolean>;
  onStop: (turn: string) => void;
}) {
  const command = useStoreState(store, (s) => s.commands[`respond:${card.id}`]);
  const item = useStoreState(store, (s) => {
    const t = s.turns[card.turn];
    return t ? itemOfThread(s, t.thread) : null;
  });
  const target = useStoreState(store, (s) => {
    const id = card.prompt.arguments?.item;
    return typeof id === "string" ? (s.items[id] ?? null) : null;
  });
  return (
    <div className={`row card-row ${turn ? "turn" : ""}`}>
      <InteractionCard card={card} command={command} item={item} target={target} onAnswer={onAnswer} onRevise={onRevise} onStop={onStop} />
    </div>
  );
}

/** A card in another thread, such as one a helper put up, is easy to miss from here. */
function Elsewhere({ count, onOpen }: { count: number; onOpen: () => void }) {
  if (count === 0) return null;
  return (
    <button className="elsewhere" onClick={onOpen}>
      <span>还有 {count} 件事等你确认</span>
      <span>去看看</span>
    </button>
  );
}

/** Marks the chat read while it is on screen. */
function useRead(store: Store, chat: string | undefined): void {
  const last = useStoreState(store, (s) => (chat ? lastIdOf(s, chat) : 0));
  useEffect(() => {
    if (!chat) return;
    const mark = () => {
      if (document.visibilityState === "visible") markRead(chat, last);
    };
    mark();
    document.addEventListener("visibilitychange", mark);
    return () => document.removeEventListener("visibilitychange", mark);
  }, [chat, last]);
}

function Status({ asks, onAsks, doing, elsewhere, connection }: { asks: number; onAsks: (() => void) | undefined; doing: Activity; elsewhere: string; connection: Connection }) {
  if (asks > 0) {
    return onAsks ? (
      <button className="chat-sub amber chat-asks" onClick={onAsks}>
        等你确认 {asks} 件事
      </button>
    ) : (
      <div className="chat-sub amber">等你确认 {asks} 件事</div>
    );
  }
  if (doing === "waiting") return <div className="chat-sub amber">等你确认</div>;
  if (doing === "working") return <div className="chat-sub">正在回…</div>;
  if (elsewhere) return <div className="chat-sub">在办「{elsewhere}」</div>;
  return <div className="chat-sub">{connection === "connecting" ? "连接中…" : "在线"}</div>;
}

export function ConnectionBanner({ connection }: { connection: Connection }) {
  if (connection === "offline") {
    return (
      <div className="conn-banner" role="status">
        <span>连不上服务器，正在重连。</span>
      </div>
    );
  }
  if (connection === "broken") {
    return (
      <div className="conn-banner broken" role="alert">
        <span>页面出错了，停止了同步。</span>
        <button className="btn btn-small btn-outline" onClick={() => location.reload()}>
          刷新
        </button>
      </div>
    );
  }
  return null;
}

/** More room where the speaker changes than between steps of one reply. */
function startsTurn(rows: Row[], i: number): boolean {
  const prev = rows[i - 1];
  const row = rows[i];
  if (!row) return false;
  if (!prev) return true;
  return (prev.kind === "user") !== (row.kind === "user");
}

const ChatRow = memo(function ChatRow({
  store,
  row,
  face,
  turnStart,
  onResend,
}: {
  store: Store;
  row: Row;
  face: string | null;
  turnStart: boolean;
  onResend: (request_id: string) => void;
}) {
  const turn = turnStart ? "turn" : "";
  switch (row.kind) {
    case "user":
      return (
        <div className={`row user ${turn}`}>
          <div className={`bubble user ${row.delivery ? "pending" : ""}`}>{row.text}</div>
          {row.delivery === "sending" && (
            <span className="bubble-note" role="status">
              发送中…
            </span>
          )}
          {row.delivery === "steer" && (
            <span className="bubble-note" role="status">
              已收到，做完这一步就看
            </span>
          )}
          {row.delivery === "failed" && row.request_id && (
            <span className="bubble-note bad" role="alert">
              没发出去 ·{" "}
              <button className="link-btn" onClick={() => onResend(row.request_id as string)}>
                重发
              </button>
            </span>
          )}
        </div>
      );
    case "assistant":
      return (
        <Assistant face={face} turn={turn}>
          <div className={`bubble assistant ${hasBlocks(row.text) ? "rich" : ""}`}>
            <Markdown text={row.text} tail={row.streaming ? <span className="caret" /> : undefined} />
          </div>
        </Assistant>
      );
    case "thinking":
      return (
        <Assistant face={face} turn={turn}>
          <div className="thinking" aria-label="正在回">
            <span />
            <span />
            <span />
          </div>
        </Assistant>
      );
    case "tools":
      return (
        <Assistant face={face} turn={turn}>
          <ToolGroup calls={row.calls} store={store} />
        </Assistant>
      );
    case "handout":
      return (
        <Assistant face={face} turn={turn}>
          <Handout jobs={row.jobs} />
        </Assistant>
      );
    case "card":
    case "foot":
      return null;
    case "compacted":
      return (
        <div className={`row woken ${turn}`}>
          <details className="woken-line">
            <summary>之前的对话已整理</summary>
            <div className="woken-text">
              <p className="sub">太长了，DQX 记不下全文，往下它只看这份摘要。你往上翻还是全的。{row.tainted && "摘要里有网页或邮件来的内容。"}</p>
              {safeText(row.summary)}
            </div>
          </details>
        </div>
      );
    case "waiting":
      return (
        <Assistant face={face} turn={turn}>
          <div className="notice waiting" role="status">
            <span className="notice-title">{row.desktop ? "等你交还电脑" : row.card?.kind === "reconcile" ? "等你确认一个结果不明的动作" : "等你答复"}</span>
            {row.card && <span className="notice-detail">{row.card.prompt.name}</span>}
          </div>
        </Assistant>
      );
    case "woken":
      return (
        <div className={`row woken ${turn}`}>
          <details className="woken-line">
            <summary>{WOKEN_BY[row.origin]}</summary>
            <div className="woken-text">{row.text}</div>
          </details>
        </div>
      );
    case "failed":
      return (
        <Assistant face={face} turn={turn}>
          <div className="notice" role="alert">
            <span className="notice-title">这条没答完</span>
            {row.reason && <span className="notice-detail">{row.reason}</span>}
          </div>
        </Assistant>
      );
  }
}, sameProps);

/** Rows are rebuilt on every event, so compare what they say rather than which object they are. */
function sameProps(
  a: { row: Row; face: string | null; turnStart: boolean; onResend: unknown },
  b: { row: Row; face: string | null; turnStart: boolean; onResend: unknown },
): boolean {
  if (a.turnStart !== b.turnStart || a.onResend !== b.onResend || a.face !== b.face) return false;
  const x = a.row as unknown as Record<string, unknown>;
  const y = b.row as unknown as Record<string, unknown>;
  const keys = Object.keys(x);
  return keys.length === Object.keys(y).length && keys.every((k) => x[k] === y[k]);
}

/** The bot's portrait stands where it starts talking, not beside every step of one reply. */
function Assistant({ face, turn, children }: { face: string | null; turn: string; children: React.ReactNode }) {
  return (
    <div className={`row assistant ${turn}`}>
      {turn ? <Face bot={face} size={36} /> : <span className="face-gap" />}
      <div className="assistant-col">{children}</div>
    </div>
  );
}

function Empty({ bot, item }: { bot: string | null; item: boolean }) {
  return (
    <div className="empty-chat">
      <Face bot={bot} size={120} />
      <p>{item ? "这件事里还没有聊天消息。想知道进展，可以直接在这里问。" : "什么事？"}</p>
    </div>
  );
}
