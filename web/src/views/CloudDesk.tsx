import { useEffect, useRef, useState } from "react";
import type { ToolCall } from "../state/selectors";
import { safeText } from "../state/describe";
import type { Store } from "../state/store";
import { desktopAction, desktopKind, inTerminal, terminalStatus } from "../state/desktop";
import { Icon } from "../components/Icon";
import "../styles/cloud.css";

type Control = { owner: "user" | "dqx"; revision: number; image?: string; frame?: string };

function Remote({ store }: { store: Store }) {
  const panel = useRef<HTMLDivElement>(null);
  const [message, setMessage] = useState("正在连接键盘和鼠标…");
  useEffect(() => {
    let closed = false;
    let retry = 0;
    let active: import("@novnc/novnc").default | undefined;
    const lost = () => {
      if (closed) return;
      setMessage("连接中断，正在重连。请确认其他窗口已断开接管。");
      retry = window.setTimeout(connect, 1800);
    };
    async function connect() {
      try {
        const { default: RFB } = await import("@novnc/novnc");
        if (closed) return;
        const { ticket } = await store.call<{ ticket: string }>("POST", "/desktop/ticket", {});
        if (!panel.current || closed) return;
        const url = new URL("/api/desktop/live", location.href);
        url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
        url.searchParams.set("ticket", ticket);
        const rfb = new RFB(panel.current, url.href, { wsProtocols: ["binary"] });
        active = rfb;
        rfb.scaleViewport = true;
        rfb.background = "transparent";
        rfb.addEventListener("connect", () => {
          if (!closed) { setMessage(""); rfb.focus(); }
        });
        rfb.addEventListener("disconnect", lost);
      } catch {
        lost();
      }
    }
    void connect();
    return () => {
      closed = true;
      clearTimeout(retry);
      active?.disconnect();
    };
  }, [store]);
  return <><div ref={panel} className="cloud-vnc" />{message && <span className="cloud-note">{message}</span>}</>;
}

function ProjectLog({ steps }: { steps: ToolCall[] }) {
  const last = steps.at(-1);
  if (!last || !inTerminal(last)) return null;
  const recent = steps.filter(c => c.args.project === last.args.project && inTerminal(c)).slice(-3);
  return <section className="project-log" aria-label="项目终端" aria-live="polite">
    <div><strong>项目终端</strong><span>{last.args.project ? safeText(String(last.args.project)) + " · /work" : "已保存的项目"}</span></div>
    {recent.map(c => {
      const action = desktopKind(c.args);
      const { manager, path, packages, command } = c.args;
      const title = action === "install" ? `${manager} install ${packages}` : action === "write" ? `写入 ${path}` : command ? String(command) : desktopAction(c);
      return <div key={c.key} className="project-line">
        <span data-state={c.state}>{terminalStatus(c)}</span>
        <code>{safeText(title.split("\n")[0] ?? "")}</code>
      </div>;
    })}
    {last.result && desktopKind(last.args) !== "write" && <pre>{safeText(last.result.content).trim().split("\n").slice(-4).join("\n")}</pre>}
  </section>;
}

export function CloudDesk({ store, steps, model }: { store: Store; steps: ToolCall[]; model: string }) {
  const [frame, setFrame] = useState<Control>();
  const [busy, setBusy] = useState(false);
  const [offline, setOffline] = useState(false);
  const [error, setError] = useState("");
  const panel = useRef<HTMLElement>(null);
  const [full, setFull] = useState(false);
  const running = steps.length > 0;
  const mine = frame?.owner === "user";
  useEffect(() => {
    let stopped = false;
    let timer = 0;
    let seen = "";
    async function refresh() {
      let next = running ? 260 : 1150;
      try {
        const value = await store.call<Control>("GET", mine ? "/desktop" : `/desktop?screen=1&seen=${seen}`);
        if (stopped) return;
        seen = value.frame ?? "";
        setFrame((old) => {
          if (old && old.revision > value.revision) return old;
          if (old && value.frame === old.frame && value.revision === old.revision && !value.image) return old;
          return value;
        });
        setOffline(false);
      } catch {
        if (stopped) return;
        setOffline(true);
        next = 1800;
      }
      timer = window.setTimeout(refresh, document.hidden ? 3000 : mine ? 850 : next);
    }
    void refresh();
    return () => { stopped = true; clearTimeout(timer); };
  }, [store, mine, running]);
  useEffect(() => {
    const sync = () => setFull(document.fullscreenElement === panel.current);
    document.addEventListener("fullscreenchange", sync);
    return () => document.removeEventListener("fullscreenchange", sync);
  }, []);
  async function toggle() {
    if (!frame || busy) return;
    setBusy(true);
    setError("");
    try {
      const value = await store.call<Control>("POST", "/desktop/control", {
        revision: frame.revision, owner: mine ? "dqx" : "user", request_id: crypto.randomUUID(),
      });
      setFrame(value);
    } catch {
      setError("未确认控制权变化，请核对当前状态后再试。");
    } finally { setBusy(false); }
  }
  return (
    <section className="cloud-pane" ref={panel} aria-label="云电脑">
      <header>
        <div className="cloud-heading"><Icon name="monitor" size={19}/><strong>云电脑</strong></div>
        <span className={"cloud-state" + (mine ? " human" : "") + (offline ? " lost" : "")} role="status">
          {offline ? "连接中断" : !frame ? "连接中" : mine ? "你在操作" : running ? "DQX 工作中" : "在线"}
        </span>
        {document.fullscreenEnabled && <button className="btn cloud-zoom" type="button" onClick={() => void (full ? document.exitFullscreen() : panel.current?.requestFullscreen())}>{full ? "退出全屏" : "全屏"}</button>}
        <button type="button" className="btn btn-primary" disabled={busy || !frame} onClick={() => void toggle()}>
          <Icon name={mine ? "sparkle" : "hand"} size={16} />{busy ? "切换中…" : mine ? "交还给 DQX" : "接管电脑"}
        </button>
      </header>
      <div className="cloud-stage"><div className="cloud-display">
        {mine ? <Remote store={store} key={frame.revision}/> : frame?.image ? <img src={frame.image} alt="DQX 的实时桌面" draggable={false} /> : <span className="cloud-note">{offline ? "正在重连云电脑…" : "正在读取桌面…"}</span>}
      </div></div>
      {!mine && <ProjectLog steps={steps} />}
      <footer><span className="cloud-detail">{model}</span><span>{error || (offline ? "画面可能已过期，正在重新连接。" : mine ? "DQX 已暂停下一步。正在运行的命令可能会执行完。交还后会重新查看屏幕。" : "接管后可直接使用键盘和鼠标。")}</span></footer>
    </section>
  );
}
