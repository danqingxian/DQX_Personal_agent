import { useCallback, useEffect, useState } from "react";
import type { Erased, Erasure, Memory, Usage } from "../api/types";
import { Icon } from "../components/Icon";
import { labelOf } from "../crew";
import { safeText } from "../state/describe";
import ASKS from "../asks.json";
import { liveTurns } from "../state/selectors";
import { useStoreState, type Store } from "../state/store";
import { useTheme, type Theme } from "../theme";
import { Devices } from "./Devices";
import { MyMac } from "./MyMac";
import { Notices } from "./Notices";
import { Page } from "./Page";
import type { Go } from "./Shell";

type Sec = "model" | "memory" | "notices" | "rules" | "devices" | "computer" | "look";
const SECS: [Sec, string][] = [
  ["model", "模型和花费"],
  ["memory", "记忆"],
  ["notices", "提醒"],
  ["rules", "权限"],
  ["devices", "设备"],
  ["computer", "电脑"],
  ["look", "外观"],
];
const SEC_KEY = "dqx.settings.sec";

/** Settings in a few sections: a list beside the open one, or on a phone the list and then the section. */
export function Settings({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const [sec, setSec] = useState<Sec | null>(() => location.hash === "#/settings?mac" ? "computer" : SECS.find(([k]) => k === sessionStorage.getItem(SEC_KEY))?.[0] ?? null);
  const pick = (k: Sec | null) => {
    setSec(k);
    if (k) sessionStorage.setItem(SEC_KEY, k);
    else sessionStorage.removeItem(SEC_KEY);
  };
  const open = sec ?? "model";
  const title = SECS.find(([k]) => k === open)?.[1] ?? "";
  return (
    <Page store={store} label="设置" onMenu={onMenu}>
      <h1>设置</h1>
      <StopAll store={store} />
      <div className={`settings ${sec ? "picked" : ""}`}>
        <nav className="set-nav" aria-label="设置">
          {SECS.map(([k, label]) => (
            <button key={k} aria-current={open === k ? "page" : undefined} onClick={() => pick(k)}>
              {label}
              <Icon name="chevron" size={16} />
            </button>
          ))}
        </nav>
        <div className="set-body">
          <button className="link-btn set-back" onClick={() => pick(null)}>
            ‹ 设置
          </button>
          <h2>{title}</h2>
          {open === "model" && (
            <>
              <Spending store={store} />
              <Models store={store} />
            </>
          )}
          {open === "memory" && <Memories store={store} />}
          {open === "notices" && <Notices store={store} />}
          {open === "rules" && <Rules />}
          {open === "devices" && <Devices store={store} />}
          {open === "computer" && (
            <>
              <Computer go={go} store={store} />
              <MyMac store={store} />
            </>
          )}
          {open === "look" && <Look />}
        </div>
      </div>
    </Page>
  );
}

function Computer({ go, store }: { go: Go; store: Store }) {
  const cloud = useStoreState(store, (s) => s.bots.some((b) => b.name === (s.threads.main?.bot ?? "dqx") && b.tools.includes("cloud_desktop")));
  return (
    <ul className="plain">
      {cloud && <li className="set">
        <button className="set-main set-link" onClick={() => { location.hash = "#/chat?desktop"; }}>
          <strong>DQX 的云电脑</strong>
          <span className="sub">DQX 可以自行浏览公开网页、写代码、安装公开依赖和跑测试。向账号页面输入或提交内容前会问你。</span>
        </button>
        <Icon name="chevron" size={16} />
      </li>}
      <li className="set">
        <button className="set-main set-link" onClick={() => go({ page: "computer" })}>
          <strong>服务器上的浏览器</strong>
          <span className="sub">打开浏览器，查看或接管页面</span>
        </button>
        <Icon name="chevron" size={16} />
      </li>
    </ul>
  );
}

/**
 * What the gate does, in the owner's words. Only what holds without exception is said, and
 * tests/test_asks_table.py drives each line through dqx/harness/policy.py; an expired card
 * denying its call is dqx/runtime/interactions.py.
 */
function Rules() {
  const always = [...new Set(Object.values(ASKS as Record<string, string>).filter(Boolean))].join("、");
  const rows: [string, string][] = [
    [always, "每次先问你"],
    ["读过网页、邮件这些外面的内容以后，往外做的事", "先问你"],
    ["打开、翻看你给助手填的「不用问你的网站」", "不问"],
    ["读过外面的内容以后，在宿主机跑命令、删记忆", "不做"],
    ["确认卡过了期还没点", "不做"],
  ];
  return (
    <ul className="plain">
      {rows.map(([what, how]) => (
        <li className="set" key={what}>
          <span className="set-main">
            <strong className="set-rule">{what}</strong>
          </span>
          <span className="sub">{how}</span>
        </li>
      ))}
    </ul>
  );
}

/** Which models the server holds a key for, and who uses which. Keys are set on the server, never here. */
function Models({ store }: { store: Store }) {
  const bots = useStoreState(store, (s) => s.bots);
  const [models, setModels] = useState<string[] | null>(null);
  useEffect(() => {
    store.models().then(setModels, () => setModels([]));
  }, [store]);
  const shown = [...new Set([...(models ?? []), ...bots.map((b) => b.model)])];
  return (
    <section>
      <h3>模型</h3>
      <ul className="plain">
        {shown.map((model) => {
          const users = bots.filter((b) => b.model === model).map((b) => labelOf(b.name));
          return (
            <li className="set" key={model}>
              <span className="set-main">
                <strong>{model}</strong>
                <span className="sub">{users.length ? `${users.join("、")} 在用` : "没有 bot 在用"}</span>
              </span>
              {models === null ? null : models.includes(model) ? <Ok>有钥匙</Ok> : <span className="job-tag">没钥匙</span>}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Spending({ store }: { store: Store }) {
  const [usage, setUsage] = useState<Usage | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    store.usage().then(setUsage, () => setFailed(true));
  }, [store]);
  return (
    <section>
      <h3>今天花了多少</h3>
      <div className="set">
        <span className="set-main">
          <strong>{usage ? `$${usage.cost_usd.toFixed(2)}` : failed ? "没读到" : "…"}</strong>
          <span className="sub">
            {usage?.limit_usd == null ? "没设每日上限" : `每天上限 $${usage.limit_usd.toFixed(2)}`}
          </span>
        </span>
      </div>
    </section>
  );
}

const THEMES: [Theme, string][] = [
  ["auto", "跟随系统"],
  ["light", "浅色"],
  ["dark", "深色"],
];

function Look() {
  const [theme, setTheme] = useTheme();
  return (
    <section>
      <div className="seg" role="group" aria-label="外观">
        {THEMES.map(([value, label]) => (
          <button key={value} aria-pressed={theme === value} onClick={() => setTheme(value)}>
            {label}
          </button>
        ))}
      </div>
    </section>
  );
}

const SHOWN = 5;

function Memories({ store }: { store: Store }) {
  const [list, setList] = useState<Memory[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [all, setAll] = useState(false);
  const load = useCallback(() => store.memories().then((m) => (setList(m), setFailed(false)), () => setFailed(true)), [store]);
  useEffect(() => void load(), [load]);
  return (
    <section>
      {failed && (
        <p className="card-state bad" role="alert">
          没读到。<button className="link-btn" onClick={() => void load()}>再试一次</button>
        </p>
      )}
      {list?.length === 0 && <p className="sub">还没记住什么。</p>}
      <ul className="plain">
        {(all ? list : list?.slice(0, SHOWN))?.map((m) => (
          <MemoryRow key={m.id} memory={m} store={store} onChanged={load} />
        ))}
      </ul>
      {!all && list && list.length > SHOWN && (
        <button className="link-btn" onClick={() => setAll(true)}>
          看全部 {list.length} 条
        </button>
      )}
    </section>
  );
}

/** Where and how long a memory holds, when that is not always and everywhere. */
function limits(memory: Memory): string {
  const parts = [memory.source.origin === "external" ? "从网页或邮件里看来的" : "你说过的"];
  if (memory.applies) parts.push(`只在「${safeText(memory.applies)}」时`);
  if (memory.until) {
    // It ends at midnight after its last day, which reads better as that day.
    const last = new Date(memory.until * 1000 - 1);
    parts.push(`临时，到 ${last.getMonth() + 1} 月 ${last.getDate()} 日`);
  }
  return parts.join(" · ");
}

/** The final choice: what goes is shown first, and what stays is said after. */
function EraseMemory({ memory, store, onClose, onErased }: { memory: Memory; store: Store; onClose: () => void; onErased: () => void }) {
  const [found, setFound] = useState<Erasure | null>(null);
  const [also, setAlso] = useState<string[]>([]);
  const [done, setDone] = useState<Erased | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  useEffect(() => {
    let live = true;
    store.erasure(memory.id).then(
      (e) => live && setFound(e),
      () => live && setProblem("没读到要清掉哪些，什么都没删。"),
    );
    return () => void (live = false);
  }, [store, memory.id]);
  const erase = () => {
    setBusy(true);
    setProblem("");
    store
      .eraseMemory(memory.id, also)
      .then(setDone, () => setProblem("没删成。有回答正在用到它的话，等它结束再试。"))
      .finally(() => setBusy(false));
  };
  if (done) {
    const left = [...done.left.files, ...(done.left.tables.length ? ["事项或提醒里的文字"] : [])];
    return (
      <div className="erase" role="status">
        <p>已彻底删除，并重新查过一遍。</p>
        {left.length > 0 && <p className="sub">这些地方还有同样的文字，要你自己处理：{left.join("、")}</p>}
        <p className="sub">以前发给模型服务商的请求和寄出的邮件，DQX 收不回来。</p>
        <button className="btn btn-soft" onClick={onErased}>
          好
        </button>
      </div>
    );
  }
  return (
    <div className="erase">
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
      {found && (
        <>
          <p>会永久清掉这条记忆{found.memories.length > 1 ? `的 ${found.memories.length} 个版本` : ""}，以及说到它的对话原文：</p>
          <ul className="plain erase-list">
            {found.messages.map((m, i) => (
              <li key={i} className="sub">
                {m.role === "user" ? "你" : "DQX"}：{safeText(m.text).slice(0, 80)}
              </li>
            ))}
          </ul>
          {found.mentions.length > 0 && (
            <>
              <p>后来的回答里可能换了说法。要一起清掉就勾上：</p>
              <ul className="plain erase-list">
                {found.mentions.map((m, i) => (
                  <li key={i}>
                    <label className="sub">
                      <input
                        type="checkbox"
                        checked={also.includes(m.turn)}
                        onChange={(e) => setAlso(e.target.checked ? [...also, m.turn] : also.filter((t) => t !== m.turn))}
                      />{" "}
                      {safeText(m.text).slice(0, 80)}
                    </label>
                  </li>
                ))}
              </ul>
            </>
          )}
          {found.files.length > 0 && <p className="sub">你的文件里也有，DQX 不会动：{found.files.join("、")}</p>}
          <p className="sub">删了就找不回来。</p>
        </>
      )}
      <span className="set-actions">
        <button className="btn btn-deny" disabled={busy || !found} onClick={erase}>
          永久删除
        </button>
        <button className="btn btn-soft" onClick={onClose}>
          算了
        </button>
      </span>
    </div>
  );
}

function MemoryRow({ memory, store, onChanged }: { memory: Memory; store: Store; onChanged: () => Promise<void> }) {
  const [text, setText] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);
  const [erasing, setErasing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const run = (change: () => Promise<void>) => {
    setBusy(true);
    setFailed(false);
    change()
      .then(onChanged)
      .then(() => setText(null))
      .catch(() => setFailed(true))
      .finally(() => setBusy(false));
  };
  if (erasing)
    return (
      <li className="set">
        <EraseMemory memory={memory} store={store} onClose={() => setErasing(false)} onErased={() => void onChanged()} />
      </li>
    );
  return (
    <li className="set">
      {text === null ? (
        <span className="set-main">
          <span className="memory-text">{safeText(memory.text)}</span>
          <span className="sub">{limits(memory)}</span>
        </span>
      ) : (
        <input className="card-note" aria-label="改这条记忆" value={text} maxLength={500} autoFocus onChange={(e) => setText(e.target.value)} />
      )}
      {failed && <span className="job-tag job-failed" role="alert">没改成</span>}
      {asking ? (
        <span className="set-actions">
          <button className="btn btn-deny" disabled={busy} onClick={() => run(() => store.deleteMemory(memory.id))}>
            不再使用
          </button>
          <button className="btn btn-deny" disabled={busy} onClick={() => setErasing(true)}>
            彻底删除…
          </button>
          <button className="btn btn-soft" onClick={() => setAsking(false)}>
            留着
          </button>
        </span>
      ) : text === null ? (
        <span className="set-actions">
          <button className="btn btn-soft" onClick={() => setText(memory.text)}>
            改
          </button>
          <button className="btn btn-soft" onClick={() => setAsking(true)}>
            删
          </button>
        </span>
      ) : (
        <span className="set-actions">
          <button className="btn btn-primary" disabled={busy || !text.trim()} onClick={() => run(() => store.editMemory(memory.id, text.trim()))}>
            存下
          </button>
          <button className="btn btn-soft" onClick={() => setText(null)}>
            算了
          </button>
        </span>
      )}
    </li>
  );
}

/** Cancels every Turn under way. Timers and watches are not Turns: the words say so, because a stop must not promise more than it does. */
function StopAll({ store }: { store: Store }) {
  const turns = useStoreState(store, (s) => s.turns);
  const commands = useStoreState(store, (s) => s.commands);
  const live = liveTurns(turns);
  const asked = live.filter((t) => ["sending", "accepted"].includes(commands[`cancel:${t.id}`]?.phase ?? ""));
  const failed = live.some((t) => ["failed", "conflict"].includes(commands[`cancel:${t.id}`]?.phase ?? ""));
  // Nothing to stop, nothing to show.
  if (live.length === 0 && !failed) return null;
  return (
    <section className="stop-all">
      <div className="set-main">
        <strong>停下正在办的事</strong>
        <span className="sub">{`${live.length} 件在办，定时任务不受影响`}</span>
        {failed && <span className="job-tag job-failed" role="alert">有的没停成，再点一次</span>}
      </div>
      <button className="btn btn-stop" disabled={live.length === 0 || asked.length === live.length} onClick={() => live.forEach((t) => store.stop(t.id))}>
        {asked.length > 0 && asked.length === live.length ? "正在停…" : "全部停下"}
      </button>
    </section>
  );
}

function Ok({ children }: { children: React.ReactNode }) {
  return (
    <span className="job-tag job-done">
      <Icon name="check" size={15} />
      {children}
    </span>
  );
}
