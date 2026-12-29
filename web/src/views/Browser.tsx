import { useCallback, useEffect, useRef, useState } from "react";
import type { BrowserInput, BrowserKey, BrowserView, Interaction } from "../api/types";
import { Rejected } from "../api/errors";
import { safeText } from "../state/describe";
import { useStoreState, type Store } from "../state/store";
import { Page } from "./Page";
import type { Go } from "./Shell";
import { askedBy } from "./Today";

const REFRESH_MS = 2_000;

const KEYS: [BrowserKey, string][] = [
  ["Enter", "回车"],
  ["Tab", "下一格"],
  ["Backspace", "退格"],
  ["Escape", "Esc"],
  ["ArrowUp", "往上"],
  ["ArrowDown", "往下"],
];

/** The bot's own browser, held by the owner: for a login or a check the bot must not do itself. */
export function BrowserPage({ store, id, go, onMenu }: { store: Store; id: string; go: Go; onMenu: () => void }) {
  const card = useStoreState(store, (s) => s.interactions[id]);
  const loaded = useStoreState(store, (s) => s.loaded);
  const who = useStoreState(store, (s) => (card ? askedBy(s, card.turn) : "DQX"));
  return (
    <Page store={store} label="接管浏览器" onMenu={onMenu}>
      {card ? (
        <Held store={store} card={card} who={who} />
      ) : (
        <>
          <h1>{loaded ? "这次接管已经结束" : "正在打开…"}</h1>
          {loaded && (
            <>
              <p className="sub">请回到对话查看进度。提交是否成功，以网站记录为准。</p>
              <div className="card-actions">
                <button className="btn btn-primary" onClick={() => go({ page: "chat" })}>
                  回到对话
                </button>
              </div>
            </>
          )}
        </>
      )}
    </Page>
  );
}

function Held({ store, card, who }: { store: Store; card: Interaction; who: string }) {
  const [view, setView] = useState<BrowserView | null>(null);
  const [lost, setLost] = useState(false);
  const [trouble, setTrouble] = useState("");
  const [text, setText] = useState("");
  const [secret, setSecret] = useState(false);
  const [busy, setBusy] = useState(false);
  // Do not clear newer input when an older send completes.
  const [typing, setTyping] = useState(false);
  // Read and set at once, so a second tap before the page draws again cannot slip a second request in.
  const sending = useRef(false);
  const command = useStoreState(store, (s) => s.commands[`respond:${card.id}`]);
  const giving = command?.phase === "sending" || command?.phase === "accepted";
  // One request at a time: an older picture must not replace a newer one, and clicks keep their order.
  const queue = useRef<Promise<void>>(Promise.resolve());
  /** Typed here but not sent into the page: giving back now would lose it without a word. */
  const unsent = text !== "";
  const canGive = !busy && !giving && !unsent;

  const look = useCallback(async () => {
    try {
      setView(await store.browserView(card.id));
      setLost(false);
    } catch {
      setLost(true);
    }
  }, [store, card.id]);

  useEffect(() => {
    let live = true;
    let timer = 0;
    const tick = () => {
      if (!live) return;
      if (document.hidden) timer = window.setTimeout(tick, REFRESH_MS);
      else {
        queue.current = queue.current.then(look);
        void queue.current.then(() => {
          if (live) timer = window.setTimeout(tick, REFRESH_MS);
        });
      }
    };
    tick();
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [look]);

  // Queue inputs with screenshots, but never wait on the next refresh to give control back.
  const act = (input: BrowserInput, done?: () => void) => {
    if (sending.current || giving) return;
    sending.current = true;
    setBusy(true);
    setTyping(input.action === "type");
    setTrouble("");
    queue.current = queue.current.then(async () => {
      try {
        await store.browserInput(card.id, input);
        done?.();
      } catch (error) {
        setTrouble(error instanceof Rejected ? "这一下没做：浏览器已经交还，或者不接受这个动作。" : "不确定这一下有没有做成，看一眼画面再决定要不要重来。");
      } finally {
        sending.current = false;
        setBusy(false);
        setTyping(false);
      }
      await look();
    });
  };
  const giveBack = () => {
    if (sending.current || !canGive) return;
    store.respond(card, { decision: "done" });
  };
  const click = (e: React.MouseEvent<HTMLButtonElement>) => {
    if (!view || giving || sending.current) return;
    // A keyboard press on the button has no place on the picture.
    if (e.detail === 0) return;
    const box = e.currentTarget.getBoundingClientRect();
    const at = (pos: number, start: number, shown: number, real: number) => Math.min(real - 1, Math.max(0, Math.floor(((pos - start) / shown) * real)));
    act({ action: "click", x: at(e.clientX, box.left, box.width, view.width), y: at(e.clientY, box.top, box.height, view.height) });
  };

  return (
    <div className="browser">
      <header>
        <h1>{who} 请你接手浏览器</h1>
        {card.prompt.reason && <p className="browser-why">{safeText(card.prompt.reason)}</p>}
        <p className="sub">
          直接点画面就行。DQX 会把输入转给远端浏览器，不记成聊天消息。交还后，助手能读到网页上显示的内容。
        </p>
      </header>
      {view ? (
        <button
          className="browser-view"
          onClick={click}
          aria-label="浏览器画面，点哪里就是点网页的哪里"
          aria-busy={busy}
          disabled={busy || giving}
          style={{ aspectRatio: `${view.width} / ${view.height}` }}
        >
          <img src={`data:image/png;base64,${view.image}`} alt="" draggable={false} />
        </button>
      ) : (
        <div className="browser-view blank" role="status">
          {lost ? "看不到画面，正在重试…" : "正在取画面…"}
        </div>
      )}
      {view && lost && (
        <p className="card-state bad" role="alert">
          画面停在刚才，正在重新取。
        </p>
      )}
      {trouble && (
        <p className="card-state bad" role="alert">
          {trouble}
        </p>
      )}
      <form
        className="browser-type"
        autoComplete="off"
        onSubmit={(e) => {
          e.preventDefault();
          // Enter in the box submits too, past the disabled button. Cleared only once taken; a failure keeps the words.
          if (text && !busy && !giving) act({ action: "type", text }, () => setText(""));
        }}
      >
        <input
          className="card-note"
          type={secret ? "password" : "text"}
          autoComplete={secret ? "new-password" : "off"}
          aria-label="要打进网页的字"
          placeholder="先点网页上的输入框，再在这里打字"
          value={text}
          readOnly={typing}
          maxLength={4096}
          onChange={(e) => setText(e.target.value)}
        />
        <button className="btn btn-soft" disabled={!text || busy || giving}>
          打进去
        </button>
      </form>
      <label className="check-line">
        <input type="checkbox" checked={secret} onChange={(e) => setSecret(e.target.checked)} />
        在这里隐藏输入内容
      </label>
      <div className="browser-keys" role="group" aria-label="按键">
        {KEYS.map(([key, label]) => (
          <button key={key} className="btn btn-soft" disabled={busy || giving} onClick={() => act({ action: "key", key })}>
            {label}
          </button>
        ))}
      </div>
      {busy && !giving && (
        <p className="card-state" role="status">
          正在等浏览器回应，请稍后再交还。
        </p>
      )}
      {unsent && !giving && !typing && (
        <p className="card-state" role="status">
          输入框里还有字没打进网页。先点“打进去”，或{" "}
          <button type="button" className="link-btn" disabled={busy} onClick={() => setText("")}>
            清空
          </button>{" "}
          再交还。
        </p>
      )}
      <p className="sub">交还后助手会重新读取当前页。提交过表单的话，请先核对网站记录。</p>
      <div className="browser-end">
        <button className="btn btn-primary btn-tall" disabled={!canGive} onClick={giveBack}>
          {giving ? "正在交还…" : command?.phase === "failed" ? "再交还一次" : "弄好了，交还"}
        </button>
        <button className="btn btn-quiet btn-tall" onClick={() => store.stop(card.turn)}>
          这件事不办了
        </button>
        {command?.message && (
          <p className="card-state bad" role="alert">
            {command.message}
          </p>
        )}
      </div>
    </div>
  );
}
