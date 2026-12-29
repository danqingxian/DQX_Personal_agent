import { useEffect, useState, useSyncExternalStore } from "react";
import { inApp, pairMac } from "../host";
import { Rejected } from "../api/errors";
import type { Bot, Computer } from "../api/types";
import { labelOf } from "../crew";
import { formatTime, safeText } from "../state/describe";
import { anyBound, choiceOf, choicesFor, codexOn, MacDesk, sameChoice, strays, type Choice, type Macs, type Pairing, type Revoke } from "../state/macs";
import { requestId, useStoreState, type Store } from "../state/store";
import "../styles/macs.css";

/**
 * 我的 Mac in 设置: the owner's own Macs, paired through the DQX menu bar app. Folded until opened,
 * and nothing is asked of the server before. Not the cloud browser on the 电脑 page.
 */
export function MyMac({ store }: { store: Store }) {
  const [open, setOpen] = useState(() => inApp || location.hash === "#/settings?mac");
  return (
    <section className="macs">
      <div className="section-head">
        <h2>我的 Mac</h2>
        <button className="btn btn-soft" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? "收起" : "展开"}
        </button>
      </div>
      <p className="sub">只在需要本机应用或你选中的文件时连接。云电脑可以独立工作。</p>
      {open && <MacPanel store={store} />}
    </section>
  );
}

/** Lives as long as the fold is open: the list is read on opening, and a pairing link is forgotten on closing. */
function MacPanel({ store }: { store: Store }) {
  const [desk] = useState(() => new MacDesk(store.call, store.now, requestId));
  const macs = useSyncExternalStore(desk.subscribe, desk.getState);
  const bots = useStoreState(store, (s) => s.bots);
  const lead = useStoreState(store, (s) => s.threads.main?.bot ?? "dqx");
  useEffect(() => {
    void desk.load();
    return () => desk.forget();
  }, [desk]);
  const [native, setNative] = useState<"idle" | "busy" | "waiting" | "failed" | "cancelled">("idle");
  async function connectHere() {
    setNative("busy");
    await desk.pair();
    const offer = desk.getState().pairing;
    if (offer.phase !== "shown") { setNative("idle"); return; }
    try {
      const ok = await pairMac(offer.uri);
      if (desk.getState().pairing.phase !== "shown") return;
      setNative(ok ? "waiting" : "cancelled");
      if (!ok) desk.forget();
    } catch {
      setNative("failed");
      desk.forget();
    }
  }
  const counting = macs.pairing.phase === "shown";
  useEffect(() => {
    if (!counting) return;
    const existing = new Set(desk.getState().computers.map((c) => c.id));
    const timer = setInterval(() => {
      desk.tick();
      if (!document.hidden) void desk.load().then(() => {
        if (desk.getState().computers.some((c) => c.online && !existing.has(c.id))) {
          desk.forget();
          setNative("idle");
        }
      });
    }, 2000);
    return () => clearInterval(timer);
  }, [desk, counting]);
  return (
    <MacView
      macs={macs}
      bots={bots}
      lead={lead}
      onRefresh={() => void desk.load()}
      onPair={() => { setNative("idle"); void desk.pair(); }}
      onNative={() => void connectHere()}
      native={native}
      onForget={() => desk.forget()}
      onRevoke={(computer) => void desk.revoke(computer)}
      onSave={(bot, choice) => store.editBot(bot, { harness: choice.harness, computer: choice.computer })}
    />
  );
}

interface MacViewProps {
  macs: Macs;
  bots: Bot[];
  lead: string;
  onRefresh: () => void;
  onPair: () => void;
  onNative: () => void;
  native: "idle" | "busy" | "waiting" | "failed" | "cancelled";
  onForget: () => void;
  onRevoke: (computer: Computer) => void;
  /** Sends exactly `{harness, computer}` for one bot. */
  onSave: (bot: string, choice: Choice) => Promise<void>;
}

/** Everything in the open fold, from props, so each state renders in a test. */
function MacView({ macs, bots, lead, onRefresh, onPair, onNative, native, onForget, onRevoke, onSave }: MacViewProps) {
  const [asking, setAsking] = useState<string | null>(null);
  const { listing, computers, pairing, revoke } = macs;
  // Kept through a refresh, so a choice not yet saved stays on screen.
  const known = macs.read;
  const main = bots.find((bot) => bot.name === lead);
  const [binding, setBinding] = useState<"idle" | "saving" | "failed">("idle");
  const quick = computers.length === 1 && computers[0]?.online && main?.harness === "dqx" && !main.computer ? computers[0] : null;
  const pending = (native === "busy" || native === "waiting") && (pairing.phase === "shown" || pairing.phase === "asking");
  async function allowMac() {
    if (!quick || !main || binding === "saving") return;
    setBinding("saving");
    try {
      await onSave(main.name, { harness: "dqx", computer: quick.id });
      setBinding("idle");
    } catch { setBinding("failed"); }
  }
  const loose = known ? strays(bots, computers) : [];
  return (
    <div className="mac-panel">
      {listing === "failed" && (
        <p className="card-state bad" role="alert">
          没查到列表。
          <button className="link-btn" onClick={onRefresh}>
            再试一次
          </button>
        </p>
      )}
      {!known && listing !== "failed" && <p className="sub">正在查…</p>}
      {known && computers.length === 0 && (
        <div className="mac-intro">
          <strong>还没有配对的 Mac</strong>
          <p className="sub">先在本机确认连接，再选择可使用它的助手。随时可以撤销。</p>
          {inApp ? <button type="button" className="btn btn-primary" disabled={pending} onClick={onNative}>
            {pending ? (native === "waiting" ? "等待设备上线…" : "请在本机确认…") : "连接这台 Mac"}
          </button> : <a className="btn btn-primary" href="dqx://connect">在 Mac 客户端中连接</a>}
          {pending && pairing.phase === "shown" && <p role="status">设备码 <strong>{new URL(pairing.uri).searchParams.get("host")?.slice(-6)}</strong></p>}
          {native === "failed" && <p role="alert">没有连接成功。请检查本机客户端后重试。</p>}
          {native === "cancelled" && <p role="status">已取消，尚未授权。</p>}
        </div>
      )}
      {quick && main && <div className="mac-intro">
        <strong>已连接 · {macName(quick)}</strong>
        <p className="sub">授权后，{labelOf(main.name)} 能请求打开本机应用。读取文件时，仍由你亲自选择。</p>
        <button type="button" className="btn btn-primary" disabled={binding === "saving" || revoke?.phase === "sending"} onClick={() => void allowMac()}>
          {binding === "saving" ? "正在授权…" : "允许 DQX 使用这台 Mac"}
        </button>
        {binding === "failed" && <span role="alert">授权没有保存，请重试。</span>}
      </div>}
      {main?.computer && computers.some((c) => c.id === main.computer && c.online) && main.harness === "dqx" &&
        <p className="sub" role="status">已授权给 {labelOf(main.name)}，<a href="#/chat">回到聊天</a> 就可以使用。</p>}
      {computers.length > 0 && (
        <ul className="plain">
          {computers.map((c) => (
            <MacRow
              key={c.id}
              computer={c}
              users={bots.filter((b) => b.computer === c.id)}
              asking={asking === c.id}
              busy={revoke?.phase === "sending" || listing === "loading"}
              onAsk={() => setAsking(c.id)}
              onCancel={() => setAsking(null)}
              onRevoke={() => {
                setAsking(null);
                onRevoke(c);
              }}
            />
          ))}
        </ul>
      )}
      {revoke && <RevokeNote revoke={revoke} computer={computers.find((c) => c.id === revoke.id) ?? null} onRetry={onRevoke} onRefresh={onRefresh} />}
      {loose.length > 0 && <p className="sub">{names(loose)}还绑着一台不在列表里的电脑，多半已经撤销了。在下面把它改回「只用 DQX」并保存，就解开了。</p>}
      <div className="card-actions">
        <button className="btn btn-soft" disabled={listing === "loading" || revoke?.phase === "sending"} onClick={onRefresh}>
          {listing === "loading" ? "正在刷新…" : "刷新"}
        </button>
        <button className="btn btn-soft" disabled={pending || pairing.phase === "asking"} onClick={onPair}>
          {pairing.phase === "asking" ? "正在生成…" : pairing.phase === "shown" ? "换一条新的" : "生成配对链接"}
        </button>
      </div>
      {!pending && <PairingBox pairing={pairing} onForget={onForget} />}
      {known && (computers.length > 0 || anyBound(bots)) && <Assistant computers={computers} bots={bots} lead={lead} onSave={onSave} />}
    </div>
  );
}

const names = (bots: Bot[]) => bots.map((b) => `「${labelOf(b.name)}」`).join("、");

/** One line of what its last report said. The page never claims more. */
function facts(c: Computer): string {
  const codex = codexOn(c);
  return [
    c.paired_at > 0 ? `${formatTime(c.paired_at)} 配对` : "",
    c.tools.length > 0 ? `报了 ${c.tools.length} 个工具` : "还没报工具",
    codex.ready ? "找到 Codex 程序" : codex.reported ? "Codex 没装好" : "没报 Codex",
  ]
    .filter(Boolean)
    .join(" · ");
}

function MacRow({
  computer,
  users,
  asking,
  busy,
  onAsk,
  onCancel,
  onRevoke,
}: {
  computer: Computer;
  users: Bot[];
  asking: boolean;
  /** A revoke is on its way, this one's or another's. */
  busy: boolean;
  onAsk: () => void;
  onCancel: () => void;
  onRevoke: () => void;
}) {
  return (
    <li className="set mac">
      <span className="set-main">
        <strong>{macName(computer)}</strong>
        <span className="sub">{facts(computer)}</span>
        {users.length > 0 && <span className="sub">在用：{users.map((b) => `${labelOf(b.name)} ${b.harness === "codex" ? "交给它的 Codex 来想" : "用它的工具"}`).join("；")}</span>}
      </span>
      <span className="set-actions">
        <span className={computer.online ? "job-tag job-done" : "job-tag"}>{computer.online ? "在线" : "离线"}</span>
        {!asking && (
          <button className="btn btn-soft" disabled={busy} onClick={onAsk}>
            撤销
          </button>
        )}
      </span>
      {asking && <ConfirmRevoke busy={busy} computer={computer} users={users} onYes={onRevoke} onNo={onCancel} />}
    </li>
  );
}

/** The second, explicit step before a revoke: which Mac, what changes after, and what it does not touch. */
function ConfirmRevoke({ busy, computer, users, onYes, onNo }: { busy: boolean; computer: Computer; users: Bot[]; onYes: () => void; onNo: () => void }) {
  return (
    <div className="mac-confirm" role="group" aria-label="确认撤销">
      <strong>撤销「{macName(computer)}」？</strong>
      <ul className="sub">
        <li>这台 Mac 会断开。要再用，需要重新配对。</li>
        <li>{users.length > 0 ? `${names(users)}以后用不上它，撤销后在下面改回「只用 DQX」。` : "现在没有助手绑着它。"}</li>
        <li>DQX 会停止向它派活。已经发往 Mac 的操作可能继续，做过的改动不会撤回。</li>
        <li>不会删这台 Mac 上的文件、登录和历史记录，DQX 里的记录也都留着。</li>
      </ul>
      <div className="card-actions">
        <button className="btn btn-deny" disabled={busy} onClick={onYes}>
          确认撤销
        </button>
        <button className="btn btn-soft" onClick={onNo}>
          留着
        </button>
      </div>
    </div>
  );
}

function RevokeNote({ revoke, computer, onRetry, onRefresh }: { revoke: Revoke; computer: Computer | null; onRetry: (c: Computer) => void; onRefresh: () => void }) {
  const name = `「${safeText(revoke.name)}」`;
  switch (revoke.phase) {
    case "sending":
      return <p className="sub" role="status">正在撤销{name}…</p>;
    case "done":
      return <p className="sub" role="status">已撤销{name}。它要重新配对才能再连上。</p>;
    case "still":
      return (
        <p className="card-state bad" role="alert">
          没撤销成，{name}还在列表里。再试不会撤销两次。
          {computer && (
            <button className="link-btn" onClick={() => onRetry(computer)}>
              再试一次
            </button>
          )}
        </p>
      );
    case "unknown":
      return (
        <p className="card-state bad" role="alert">
          撤销{name}的回执没收到，列表也没读到，还不知道成没成。
          <button className="link-btn" onClick={onRefresh}>
            刷新看看
          </button>
        </p>
      );
    case "refused":
      return (
        <p className="card-state bad" role="alert">
          服务器没收这次撤销。
          <button className="link-btn" onClick={onRefresh}>
            刷新看看
          </button>
        </p>
      );
  }
}

/** The link, or why there is none. It is never put anywhere but this box and, when the owner asks, the clipboard. */
function PairingBox({ pairing, onForget }: { pairing: Pairing; onForget: () => void }) {
  switch (pairing.phase) {
    case "none":
    case "asking":
      return null;
    case "shown":
      return <PairingLink key={pairing.until} uri={pairing.uri} left={pairing.left} onForget={onForget} />;
    case "expired":
      return <p className="sub" role="status">配对链接过期了，已经清掉。要配对就再生成一条。</p>;
    case "no_relay":
      return (
        <p className="card-state bad" role="alert">
          暂时无法配对。请先配置转发服务器（DQX_LINK_RELAY）并重启 DQX。
        </p>
      );
    case "failed":
      return (
        <p className="card-state bad" role="alert">
          没拿到配对链接，再点一次。之前那条可能已经作废，以新生成的为准。
        </p>
      );
  }
}

const COPY_SAID = { idle: "", done: "已复制", failed: "没复制成。长按或选中上面的链接，手动复制。" } as const;

function PairingLink({ uri, left, onForget }: { uri: string; left: number; onForget: () => void }) {
  const [said, setSaid] = useState<keyof typeof COPY_SAID>("idle");
  // Called straight from the click, so the press still counts as the gesture a phone asks for.
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(uri);
      setSaid("done");
    } catch {
      setSaid("failed");
    }
  };
  return (
    <div className="mac-pair">
      <p className="sub">只在你信任的 Mac 上使用此链接。它只可使用一次。</p>
      <label className="form-field">
        <span>配对链接</span>
        <textarea className="mac-link" readOnly rows={4} value={uri} spellCheck={false} onFocus={(e) => e.currentTarget.select()} />
      </label>
      <p className="sub">
        请仅粘贴到自己 Mac 菜单栏的「配对这台电脑…」。拿到链接的人也能配对。限用一次，还剩 {Math.floor(left / 60)} 分 {left % 60} 秒。换一条会让旧链接失效，清除只会隐藏它。
      </p>
      <div className="card-actions">
        <button className="btn btn-primary" onClick={() => void copy()}>
          复制配对链接
        </button>
        <button className="btn btn-soft" onClick={onForget}>
          清除
        </button>
        <span className={said === "failed" ? "sub mac-bad" : "sub"} role="status">
          {COPY_SAID[said]}
        </span>
      </div>
      <p className="sub">另一台 Mac 在菜单栏选择「配对这台电脑」，粘贴链接。上线后就能在这里授权。</p>
    </div>
  );
}

function macName(c: Computer) {
  // The menu bar app intentionally reports the same name, “Mac”, on every device.
  return `${safeText(c.name)} · ${c.id.slice(-6)}`;
}

function Assistant({ computers, bots, lead, onSave }: Pick<MacViewProps, "bots" | "lead" | "onSave"> & { computers: Computer[] }) {
  const [name, setName] = useState(lead);
  const bot = bots.find((b) => b.name === name) ?? bots[0];
  const [busy, setBusy] = useState(false);
  if (!bot) return null;
  return (
    <div className="mac-who">
      <label className="form-field">
        <span>选择助手</span>
        <select disabled={busy} value={bot.name} onChange={(e) => setName(e.target.value)}>
          {bots.map((b) => <option key={b.name} value={b.name}>{labelOf(b.name)}</option>)}
        </select>
      </label>
      <Binding key={bot.name} bot={bot} computers={computers} onSave={onSave} busy={busy} setBusy={setBusy} />
    </div>
  );
}

function Binding({ bot, computers, onSave, busy, setBusy }: Pick<MacViewProps, "onSave"> & { computers: Computer[]; bot: Bot; busy: boolean; setBusy: (busy: boolean) => void }) {
  const [draft, setDraft] = useState<Choice | null>(null);
  const [message, setMessage] = useState("");
  const current = choiceOf(bot);
  const choice = draft ?? current;
  const device = computers.find((c) => c.id === choice.computer);
  const options = choicesFor(computers);
  const index = options.findIndex((o) => sameChoice(o, choice));
  const codex = device && codexOn(device);
  const unavailable = index < 0 || (choice.harness === "codex" && !codex?.ready);
  const save = async () => {
    setBusy(true);
    setMessage("");
    try {
      await onSave(bot.name, choice);
      setDraft(null);
      setMessage("已保存。");
    } catch (error) {
      setMessage(error instanceof Rejected ? "保存失败，请刷新设备列表再试。" : "没收到确认，请重新打开设置核对。");
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <label className="form-field">
        <span>执行方式</span>
        <select disabled={busy} value={index} onChange={(e) => {
          setDraft(options[Number(e.target.value)] ?? null);
          setMessage("");
        }}>
          {index < 0 && <option disabled value={-1}>原设备不在列表中</option>}
          {options.map((o, i) => {
            const c = computers.find((m) => m.id === o.computer);
            const method = o.harness === "dqx" ? "DQX 调用工具" : "由 Codex 处理";
            return <option key={i} value={i}>{c ? `${macName(c)} · ${method}` : "只用 DQX"}</option>;
          })}
        </select>
      </label>
      {index < 0 && <p className="sub">原设备可能已经撤销，请重新选择。</p>}
      {device && choice.harness === "dqx" && <p className="sub">{device.tools.includes("mac_open") ? "打开本地应用和分享文本前会征求确认。文件由你在 Mac 上选择。" : "可用能力由这台 Mac 的客户端提供。"}</p>}
      {device && choice.harness === "codex" && (
        <>
          {!codex?.ready && <p className="sub mac-bad">{safeText(codex?.hint || "设备尚未报告可用的 Codex。请检查安装后刷新。")}</p>}
          <p className="sub">Mac 上的 Codex 只接收新增消息和工具结果，可能使用远端模型。在 DQX 里补充的要求不会自动同步到之前的 Codex 会话。设备只报告程序是否安装，无法确认登录。离线等待计入整轮的 12 小时时限。</p>
          <p className="sub">工作目录是 <code>~/DQX/&lt;助手名&gt;</code>。该目录内可能发生本地修改。调用 DQX 的工具仍需通过原有权限检查。</p>
        </>
      )}
      <p className="sub">只对「{labelOf(bot.name)}」新排入的工作生效。已排入的工作沿用原设置。</p>
      <div className="card-actions">
        <button className="btn btn-primary" disabled={busy || unavailable || sameChoice(choice, current)} onClick={() => void save()}>
          {busy ? "保存中…" : "保存"}
        </button>
        <span className="sub" role="status">{message}</span>
      </div>
    </>
  );
}
