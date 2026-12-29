import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent, PointerEvent, ReactNode } from "react";
import type { Attachment, Task } from "../api/pages";
import { Face } from "../components/Face";
import { useTasks, type Store } from "../state/store";
import { explain } from "../state/tasks";
import { Page } from "./Page";
import type { Go } from "./Shell";
import "../styles/computer.css";

// Shapes of /api/computer (docs/CONTRACT.md, dqx/app/pages/computer). The browser runs on the
// machine that runs DQX, offline, and is thrown away when closed.
type Text = Extract<Attachment, { type: "text" }>;
export interface Target {
  id: string;
  name: string;
  url: string;
  description: string;
}
export interface Info {
  available: boolean;
  issue: string;
  targets: Target[];
}
export interface Frame {
  session: string;
  version: number;
  owner: "dqx" | "user";
  target: "osaka" | "snapshot";
  title: string;
  url: string;
  width: number;
  height: number;
  image: string;
  text: string;
  truncated: boolean;
  source: Text;
  note: string;
  needsOwner: boolean;
  canNext: boolean;
  /** Paragraphs fully on screen, counted from 1. Null when none is whole. */
  first?: number | null;
  last?: number | null;
  total?: number;
  pinned?: number[];
}
type Who = "dqx" | "user";
type Spot = { x: number; y: number };
interface Step {
  id: number;
  who: Who;
  text: string;
}
/** Which task the open passage came from, to put the marked text back there. */
interface Origin {
  task: string;
  name: string;
}
type Load = { state: "loading" } | { state: "failed"; error: string } | { state: "ready"; info: Info };

const SCREEN_STEP = 768;

/** Where a point on the shown picture lands on the real screen, in whole pixels. */
export function pixel(fraction: number, size: number): number {
  return Math.min(size - 1, Math.max(0, Math.round(fraction * size)));
}

/** A scroll the server takes: whole pixels, at most one screen either way. */
export function scrollAmount(dy: number): number {
  return Math.min(SCREEN_STEP, Math.max(-SCREEN_STEP, Math.round(dy)));
}

/** One wheel turn moves at least a few lines, so a trackpad nudge is not lost under the throttle. */
export function wheelAmount(deltaY: number, lines: boolean, scale: number): number {
  const raw = lines ? deltaY * 32 : deltaY;
  return scrollAmount(Math.sign(raw) * Math.max(120, Math.abs(raw * scale) * 3));
}

/** Open tasks that hold something to read. A file's text stays on the server, so a file always counts. */
export function readable(tasks: Task[]): { task: Task; sources: Task["sources"] }[] {
  return tasks
    .filter((t) => !t.archived)
    .map((task) => ({ task, sources: task.sources.filter((s) => s.type === "file" || (s.text ?? "").trim() !== "") }))
    .filter((c) => c.sources.length > 0);
}

/** The paragraphs on screen, kept inside the passage even when no paragraph is whole. */
export function span(frame: Pick<Frame, "first" | "last" | "total">): { first: number; last: number; total: number } {
  const total = frame.total ?? 0;
  const first = Math.min(total, Math.max(1, frame.first ?? 1));
  return { first, last: Math.min(total, Math.max(first, frame.last ?? first)), total };
}

const short = (s: string, n: number) => (s.length > n ? `${s.slice(0, n)}…` : s);

/** A disposable browser for practice and for marking passages of the owner's material. */
export function ComputerPage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const [load, setLoad] = useState<Load>({ state: "loading" });
  const read = useCallback(
    () =>
      store.call<Info>("GET", "/computer").then(
        (info) => setLoad({ state: "ready", info }),
        (error: unknown) => setLoad({ state: "failed", error: explain(error) }),
      ),
    [store],
  );
  useEffect(() => {
    void read();
  }, [read]);
  const again = () => {
    setLoad({ state: "loading" });
    void read();
  };
  return (
    <Page store={store} label="电脑" wide onMenu={onMenu}>
      <div className="computer">
        {load.state === "loading" && <p className="sub">正在看运行 DQX 的那台机器能不能开浏览器…</p>}
        {load.state === "failed" && (
          <>
            <h1>电脑</h1>
            <p className="card-state bad" role="alert">
              {load.error}
            </p>
            <div className="card-actions">
              <button className="btn btn-soft" onClick={again}>
                再试一次
              </button>
            </div>
          </>
        )}
        {load.state === "ready" && (load.info.available ? <Workbench store={store} go={go} info={load.info} /> : <Missing issue={load.info.issue} onRetry={again} />)}
      </div>
    </Page>
  );
}

function Missing({ issue, onRetry }: { issue: string; onRetry: () => void }) {
  return (
    <>
      <h1>电脑</h1>
      <section className="card cp-missing">
        <h2>还开不了浏览器</h2>
        <p>{issue}</p>
        <p className="sub">浏览器开在运行 DQX 的那台机器上，不是你现在看这一页的设备。那台机器要有：</p>
        <ol>
          <li>Google Chrome 或 Chromium。</li>
          <li>Node，以及在 DQX 的代码目录里运行过一次 npm --prefix computer ci。</li>
        </ol>
        <p className="sub">装好后不用重启 DQX，回到这里点一下。</p>
        <div className="card-actions">
          <button className="btn btn-primary" onClick={onRetry}>
            再查一次
          </button>
        </div>
      </section>
    </>
  );
}

/** One browser at a time. Actions go one by one, so a double click cannot spend the same picture twice. */
function Workbench({ store, go, info }: { store: Store; go: Go; info: Info }) {
  const [frame, setFrame] = useState<Frame | null>(null);
  const [origin, setOrigin] = useState<Origin | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [steps, setSteps] = useState<Step[]>([]);
  const [mark, setMark] = useState<Spot | null>(null);
  const [handed, setHanded] = useState(false);
  const [taken, setTaken] = useState<Text | null>(null);
  const busy = useRef(false);
  const held = useRef<{ session: string; version: number } | null>(null);
  const counter = useRef(0);

  // The server keeps at most four browsers. Leaving the page gives this one back.
  useEffect(() => {
    const bye = () => {
      const open = held.current;
      held.current = null;
      if (open) store.call("POST", "/computer", { action: "close", ...open, request_id: crypto.randomUUID() }).catch(() => undefined);
    };
    window.addEventListener("pagehide", bye);
    return () => {
      window.removeEventListener("pagehide", bye);
      bye();
    };
  }, [store]);

  const post = <T,>(body: object) => store.call<T>("POST", "/computer", { ...body, request_id: crypto.randomUUID() });
  const log = (who: Who, text: string) => {
    counter.current += 1;
    const id = counter.current;
    setSteps((list) => [...list, { id, who, text }].slice(-6));
  };
  const show = (next: Frame, who: Who, fallback: string) => {
    held.current = { session: next.session, version: next.version };
    setFrame(next);
    setMark(null);
    setTaken(null);
    log(who, next.note || fallback);
  };
  const run = async (label: string, job: () => Promise<void>) => {
    if (busy.current) return;
    busy.current = true;
    setPending(label);
    setError("");
    try {
      await job();
    } catch (e) {
      setError(explain(e));
    } finally {
      busy.current = false;
      setPending(null);
    }
  };
  const fresh = () => {
    setSteps([]);
    setHanded(false);
    setTaken(null);
  };

  const practice = (target: Target) =>
    void run(`正在打开${target.name}`, async () => {
      fresh();
      setOrigin(null);
      const first = await post<Frame>({ action: "open", target: target.id });
      show(first, "dqx", `DQX 打开了${target.name}`);
      // In the practice DQX takes the first step by a fixed rule, then stops for the owner.
      if (first.canNext) {
        setPending("DQX 在找可选时段");
        show(await post<Frame>({ action: "next", session: first.session, version: first.version }), "dqx", "DQX 走了一步");
      }
    });

  const spread = (task: Task, source: Task["sources"][number]) =>
    void run(`正在打开「${short(source.name, 16)}」`, async () => {
      fresh();
      const first = await post<Frame>({ action: "snapshot", id: task.id, revision: task.revision, source: source.id });
      setOrigin({ task: task.id, name: source.name });
      show(first, "dqx", `DQX 把「${source.name}」摊开了`);
    });

  if (!frame) return <Start store={store} info={info} pending={pending} error={error} onPractice={practice} onOpen={spread} />;

  const f = frame;
  const step = (action: string, label: string, who: Who, fallback: string, more: object = {}) =>
    void run(label, async () => {
      show(await post<Frame>({ action, session: f.session, version: f.version, ...more }), who, fallback);
      if (action === "release") setHanded(true);
      if (action === "takeover") setHanded(false);
    });
  const snap = f.target === "snapshot";
  const close = () =>
    void run("正在关闭", async () => {
      // An expired browser is gone already; the page lets go of it either way.
      await post({ action: "close", session: f.session, version: f.version }).catch(() => undefined);
      held.current = null;
      setFrame(null);
      setOrigin(null);
      fresh();
    });
  const extract = () =>
    void run("正在取出原文", async () => {
      // Unmarked, only whole paragraphs on screen come out. The server would hand back a bare heading.
      if (!f.pinned?.length && !f.text.trim()) return setError("这一屏没有完整的段落。往下翻一点，或标记几段再取。");
      const got = await post<Text>({ action: "extract", session: f.session, version: f.version });
      setTaken(got);
      log("dqx", `取出了 ${got.text.length} 字`);
    });
  const material = snap ? taken : handed && f.owner === "dqx" && f.source.text.trim() ? f.source : null;

  return (
    <Desk
      frame={f}
      origin={origin}
      store={store}
      pending={pending}
      error={error}
      steps={steps}
      mark={mark}
      onClick={(x, y, spot) => {
        setMark(spot);
        step("click", snap ? "正在标记这一段" : "正在点这里", "user", snap ? "你点了一段" : "你点了一下", { x, y });
      }}
      onScroll={(dy) => step("scroll", dy > 0 ? "正在往下翻" : "正在往上翻", "user", dy > 0 ? "你往下翻了" : "你往上翻了", { dy })}
      onFind={(query) => step("locate", `正在找「${short(query, 12)}」`, f.owner, `找到下一处「${short(query, 12)}」`, { query })}
      onStep={step}
      onExtract={extract}
      onClose={close}
    >
      {material && <Bring store={store} go={go} source={material} origin={snap ? origin : null} onAgain={() => setTaken(null)} />}
    </Desk>
  );
}

function Start({
  store,
  info,
  pending,
  error,
  onPractice,
  onOpen,
}: {
  store: Store;
  info: Info;
  pending: string | null;
  error: string;
  onPractice: (target: Target) => void;
  onOpen: (task: Task, source: Task["sources"][number]) => void;
}) {
  const sample = info.targets.find((t) => t.id === "osaka");
  return (
    <>
      <h1>电脑</h1>
      {pending && (
        <p className="card-state" role="status">
          {pending}…
        </p>
      )}
      {error && (
        <p className="card-state bad" role="alert">
          {error}
        </p>
      )}
      <div className="cp-start">
        <section className="card">
          <span className="cp-tag">演练 · 不会下单</span>
          <h2>{sample?.name ?? "练习页"}</h2>
          <p className="sub">{sample?.description ?? "现在没有可练习的页面。"}</p>
          {sample && (
            <div className="card-actions">
              <button className="btn btn-primary" disabled={!!pending} onClick={() => onPractice(sample)}>
                开始练习
              </button>
            </div>
          )}
        </section>
        <Passage store={store} pending={pending} onOpen={onOpen} />
      </div>
    </>
  );
}

/** Pick one source of one task to read in the browser. */
function Passage({ store, pending, onOpen }: { store: Store; pending: string | null; onOpen: (task: Task, source: Task["sources"][number]) => void }) {
  const { list, loaded } = useTasks(store);
  const [pick, setPick] = useState<{ task: string; source: string } | null>(null);
  const id = useId();
  const choices = readable(list);
  const chosen = choices.find((c) => c.task.id === pick?.task) ?? choices[0];
  const source = chosen && (chosen.sources.find((s) => s.id === pick?.source) ?? chosen.sources[0]);
  return (
    <section className="card cp-pick">
      <span className="cp-tag">你的资料 · 只读副本</span>
      <h2>拿一份原文来细读</h2>
      {!loaded && <p className="sub">正在读任务…</p>}
      {loaded && !chosen && <p className="sub">还没有可读的资料。</p>}
      {chosen && source && (
        <>
          <label className="form-field">
            <span>任务</span>
            <select value={chosen.task.id} onChange={(e) => setPick({ task: e.target.value, source: "" })}>
              {choices.map((c) => (
                <option key={c.task.id} value={c.task.id}>
                  {c.task.title || c.task.goal}
                </option>
              ))}
            </select>
          </label>
          <fieldset className="form-field cp-sources">
            <legend>资料</legend>
            {chosen.sources.map((s) => (
              <label key={s.id} className="check-line">
                <input type="radio" name={id} checked={s.id === source.id} onChange={() => setPick({ task: chosen.task.id, source: s.id })} />
                <span>
                  <strong>{s.name}</strong>
                  <span className="sub">{s.type === "file" && !s.text ? "文件" : `${s.text.length} 字${s.truncated ? "，只读到前面一部分" : ""}`}</span>
                </span>
              </label>
            ))}
          </fieldset>
          <pre className="field-pre cp-peek">{source.text ? short(source.text.trim(), 160) : "文件的原文在服务器上，打开后就能看到。"}</pre>
          <div className="card-actions">
            <button className="btn btn-primary" disabled={!!pending} onClick={() => onOpen(chosen.task, source)}>
              打开这份资料
            </button>
          </div>
        </>
      )}
    </section>
  );
}

function Desk({
  frame,
  origin,
  store,
  pending,
  error,
  steps,
  mark,
  onClick,
  onScroll,
  onFind,
  onStep,
  onExtract,
  onClose,
  children,
}: {
  frame: Frame;
  origin: Origin | null;
  store: Store;
  pending: string | null;
  error: string;
  steps: Step[];
  mark: Spot | null;
  onClick: (x: number, y: number, spot: Spot) => void;
  onScroll: (dy: number) => void;
  onFind: (query: string) => void;
  onStep: (action: string, label: string, who: Who, fallback: string) => void;
  onExtract: () => void;
  onClose: () => void;
  children: ReactNode;
}) {
  const { list } = useTasks(store);
  const snap = frame.target === "snapshot";
  const mine = frame.owner === "user";
  const task = origin && list.find((t) => t.id === origin.task);
  const pinned = [...(frame.pinned ?? [])].sort((a, b) => a - b);
  const status = pending ?? (mine ? (snap ? "你在标记原文" : "你在操作") : frame.needsOwner ? "DQX 停下了，等你接手" : snap ? "DQX 陪你读" : "DQX 在操作");
  return (
    <div className={`cp-desk ${mine ? "is-user" : ""}`}>
      <header className="cp-who" aria-live="polite">
        {mine ? (
          <span className="cp-you" aria-hidden="true">
            你
          </span>
        ) : (
          <Face bot={null} size={40} />
        )}
        <div>
          <strong>{status}</strong>
          <span className="sub">{frame.note || frame.title}</span>
        </div>
        <span className="cp-tag">{snap ? "你的资料 · 只读副本" : "演练 · 不会下单"}</span>
      </header>
      {error && (
        <p className="card-state bad" role="alert">
          {error}
        </p>
      )}
      <div className="cp-main">
        <div className="cp-monitor">
          <div className="cp-bar">
            <span className="cp-addr">{snap ? `${task?.title || task?.goal || "任务"} · ${origin?.name ?? frame.title}` : frame.title}</span>
            <span className="cp-owner">{mine ? "你在操作" : "DQX 在操作"}</span>
          </div>
          {snap && <Find pending={pending} onFind={onFind} />}
          <Screen frame={frame} live={mine} pending={pending} mark={mark} onClick={onClick} onScroll={onScroll} />
          {snap && (frame.total ?? 0) > 0 && <Range frame={frame} pinned={pinned} />}
          {mine ? (
            <div className="cp-scrolls">
              <span className="sub">{snap ? "点一段标记，再点一次取消。" : "点画面，或上下拖动来翻。"}</span>
              <button className="btn btn-soft" disabled={!!pending} onClick={() => onScroll(-480)}>
                往上翻
              </button>
              <button className="btn btn-soft" disabled={!!pending} onClick={() => onScroll(480)}>
                往下翻
              </button>
            </div>
          ) : (
            <p className="sub cp-hint">{snap ? "接手后可以点段落标记，也能直接翻。" : frame.needsOwner ? "画面在等你。接手后可以直接点和翻。" : "现在只能看。接手后可以直接点和翻。"}</p>
          )}
        </div>
        <aside className="cp-side">
          <section className="card">
            <h2>{snap ? (origin?.name ?? frame.title) : frame.title}</h2>
            <p className="sub">{snap ? `来自「${task?.title || task?.goal || "任务"}」` : `第 ${frame.version} 步`}</p>
            <div className="cp-actions">
              {mine ? (
                <button className="btn btn-primary" disabled={!!pending} onClick={() => onStep("release", "正在交还", "user", "你交还给了 DQX")}>
                  交还给 DQX
                </button>
              ) : (
                <button className={`btn btn-primary ${frame.needsOwner ? "cp-call" : ""}`} disabled={!!pending} onClick={() => onStep("takeover", "正在接手", "user", "你接手了")}>
                  {snap ? "我来标记" : "我来接手"}
                </button>
              )}
              {!mine && frame.canNext && (
                <button className="btn btn-soft" disabled={!!pending} onClick={() => onStep("next", snap ? "正在往后读" : "DQX 在走下一步", "dqx", snap ? "往后读了一屏" : "DQX 走了一步")}>
                  {snap ? "往后读一屏" : "让 DQX 走下一步"}
                </button>
              )}
              <button className="btn btn-soft" disabled={!!pending} onClick={() => onStep("read", "正在刷新画面", frame.owner, "刷新了画面")}>
                刷新画面
              </button>
              <button className="btn btn-quiet" disabled={!!pending} onClick={onClose}>
                关闭浏览器
              </button>
            </div>
          </section>
          {snap && (
            <section className="card cp-pins">
              <h2>{pinned.length ? `标记了 ${pinned.length} 段` : "还没标记段落"}</h2>
              {pinned.length > 0 ? (
                <ul className="plain" aria-label="标记的段落">
                  {pinned.map((n) => (
                    <li key={n}>第 {n} 段</li>
                  ))}
                </ul>
              ) : (
                <p className="sub">不标记的话，取出的是画面里完整的几段。</p>
              )}
              {mine ? (
                <p className="sub">标记好后交还给 DQX，就能取出来。</p>
              ) : (
                <div className="cp-actions">
                  <button className="btn btn-soft" disabled={!!pending} onClick={onExtract}>
                    {pinned.length ? `取出这 ${pinned.length} 段` : "取出这一屏的字"}
                  </button>
                </div>
              )}
            </section>
          )}
          <Steps steps={steps} pending={pending} />
          {!snap && frame.text && (
            <details className="more cp-text">
              <summary>画面里的文字{frame.truncated ? "（只取了前面一部分）" : ""}</summary>
              <pre className="field-pre">{frame.text}</pre>
            </details>
          )}
          {children}
        </aside>
      </div>
    </div>
  );
}

function Find({ pending, onFind }: { pending: string | null; onFind: (query: string) => void }) {
  const [query, setQuery] = useState("");
  return (
    <form
      className="cp-find"
      role="search"
      onSubmit={(e) => {
        e.preventDefault();
        if (query.trim()) onFind(query.trim());
      }}
    >
      <input className="card-note" type="search" aria-label="在资料里找" maxLength={240} value={query} onChange={(e) => setQuery(e.target.value)} placeholder="找一个词，比如 入住" enterKeyHint="search" />
      <button className="btn btn-soft" disabled={!!pending || !query.trim()}>
        找下一处
      </button>
    </form>
  );
}

function Range({ frame, pinned }: { frame: Frame; pinned: number[] }) {
  const { first, last, total } = span(frame);
  return (
    <div className="cp-range">
      <span className="sub">
        第 {first}–{last} 段，共 {total} 段
      </span>
      <span className="cp-track" aria-hidden="true">
        <i style={{ left: `${((first - 1) / total) * 100}%`, width: `${Math.max(4, ((last - first + 1) / total) * 100)}%` }} />
        {pinned.map((n) => (
          <b key={n} style={{ left: `${((n - 0.5) / total) * 100}%` }} />
        ))}
      </span>
    </div>
  );
}

function Steps({ steps, pending }: { steps: Step[]; pending: string | null }) {
  if (!steps.length && !pending) return null;
  return (
    <ol className="plain cp-steps" aria-label="刚才的动作">
      {steps.map((s) => (
        <li key={s.id} className={s.who === "user" ? "is-user" : ""}>
          <b>{s.who === "user" ? "你" : "DQX"}</b>
          {s.text}
        </li>
      ))}
      {pending && <li className="is-now">{pending}…</li>}
    </ol>
  );
}

/** The picture of the browser. It takes clicks and scrolls only while the owner holds it. */
function Screen({ frame, live, pending, mark, onClick, onScroll }: { frame: Frame; live: boolean; pending: string | null; mark: Spot | null; onClick: (x: number, y: number, spot: Spot) => void; onScroll: (dy: number) => void }) {
  const box = useRef<HTMLDivElement>(null);
  const press = useRef<{ x: number; y: number; id: number } | null>(null);
  const quiet = useRef(0);
  const [aim, setAim] = useState<Spot | null>(null);
  const { width, height } = frame;
  const scale = () => {
    const rect = box.current?.getBoundingClientRect();
    return rect && rect.height > 0 ? height / rect.height : 1;
  };
  const fire = (spot: Spot) => onClick(pixel(spot.x, width), pixel(spot.y, height), spot);
  const scroll = (dy: number) => {
    const n = scrollAmount(dy);
    if (n !== 0) onScroll(n);
  };

  // React listens to the wheel passively; this one must stop the page from scrolling instead.
  useEffect(() => {
    const el = box.current;
    if (!el || !live) return;
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      if (pending || Date.now() < quiet.current) return;
      const rect = el.getBoundingClientRect();
      const dy = wheelAmount(e.deltaY, e.deltaMode === 1, rect.height > 0 ? height / rect.height : 1);
      // A sideways swipe has no vertical part, and the server refuses a scroll of nothing.
      if (dy === 0) return;
      quiet.current = Date.now() + 500;
      onScroll(dy);
    };
    el.addEventListener("wheel", wheel, { passive: false });
    return () => el.removeEventListener("wheel", wheel);
  }, [live, pending, height, onScroll]);

  const spotAt = (clientX: number, clientY: number): Spot | null => {
    const rect = box.current?.getBoundingClientRect();
    if (!rect || !rect.width || !rect.height) return null;
    return { x: Math.min(1, Math.max(0, (clientX - rect.left) / rect.width)), y: Math.min(1, Math.max(0, (clientY - rect.top) / rect.height)) };
  };
  const down = (e: PointerEvent<HTMLDivElement>) => {
    if (live && !pending && e.isPrimary) press.current = { x: e.clientX, y: e.clientY, id: e.pointerId };
  };
  const up = (e: PointerEvent<HTMLDivElement>) => {
    const start = press.current;
    press.current = null;
    if (!start || start.id !== e.pointerId || !live || pending) return;
    const dx = e.clientX - start.x;
    const dy = e.clientY - start.y;
    // A vertical drag scrolls, as on a phone. Only a tap that stayed put is a click.
    if (Math.abs(dy) > 14 && Math.abs(dy) > Math.abs(dx)) return scroll(-dy * scale());
    const spot = Math.hypot(dx, dy) < 10 && spotAt(e.clientX, e.clientY);
    if (spot) fire(spot);
  };
  const key = (e: KeyboardEvent<HTMLDivElement>) => {
    if (!live) return;
    const stride = e.shiftKey ? 0.1 : 0.025;
    const move = (dx: number, dy: number) => {
      e.preventDefault();
      setAim((a) => ({ x: Math.min(1, Math.max(0, (a?.x ?? 0.5) + dx)), y: Math.min(1, Math.max(0, (a?.y ?? 0.5) + dy)) }));
    };
    if (e.key === "ArrowLeft") move(-stride, 0);
    else if (e.key === "ArrowRight") move(stride, 0);
    else if (e.key === "ArrowUp") move(0, -stride);
    else if (e.key === "ArrowDown") move(0, stride);
    else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (!e.repeat && !pending) fire(aim ?? { x: 0.5, y: 0.5 });
    } else if (e.key === "PageDown" || e.key === "PageUp") {
      e.preventDefault();
      if (!e.repeat && !pending) scroll(e.key === "PageDown" ? 480 : -480);
    }
  };
  const snap = frame.target === "snapshot";
  return (
    <div
      ref={box}
      className={`cp-screen ${live ? "is-live" : ""}`}
      style={{ aspectRatio: `${width} / ${height}` }}
      tabIndex={live ? 0 : -1}
      role={live ? "application" : undefined}
      aria-label={live ? (snap ? "资料画面。点一段标记，再点一次取消。方向键移动准星，回车点击，翻页键上下翻。" : "网页画面。点一下或用方向键移动准星，回车点击，翻页键上下翻。") : undefined}
      aria-busy={pending ? true : undefined}
      onPointerDown={down}
      onPointerUp={up}
      onPointerCancel={() => {
        press.current = null;
      }}
      onKeyDown={key}
      onBlur={() => setAim(null)}
    >
      <img src={frame.image} alt={`${frame.title} 的画面`} draggable={false} />
      {mark && <span className="cp-mark" style={{ left: `${mark.x * 100}%`, top: `${mark.y * 100}%` }} aria-hidden="true" />}
      {live && aim && <span className="cp-aim" style={{ left: `${aim.x * 100}%`, top: `${aim.y * 100}%` }} aria-hidden="true" />}
    </div>
  );
}

/** What came out of the browser, put into a task. Both ways start DQX's work on that task right away. */
function Bring({ store, go, source, origin, onAgain }: { store: Store; go: Go; source: Text; origin: Origin | null; onAgain: () => void }) {
  const { list } = useTasks(store);
  const [goal, setGoal] = useState("");
  const [asking, setAsking] = useState(false);
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState("");
  const task = origin && list.find((t) => t.id === origin.task && !t.archived);
  const room = task && task.sources.length < 8 ? task : null;
  const name = task ? task.title || task.goal : "";
  const start = async () => {
    setSending(true);
    setProblem("");
    try {
      go({ page: "task", id: await store.tasks.create({ goal: goal.trim(), sources: [source], watch: false }) });
    } catch (error) {
      setProblem(explain(error));
      setSending(false);
    }
  };
  const attach = async (into: Task) => {
    setSending(true);
    setProblem("");
    const wrong = await store.tasks.change(into, { action: "attach", sources: [source] });
    if (!wrong) return go({ page: "task", id: into.id });
    setProblem(wrong);
    setSending(false);
  };
  return (
    <section className="card cp-bring" aria-live="polite">
      <h2>{origin ? "取出的原文" : "带进一个任务"}</h2>
      <p className="sub">
        {source.name} · {source.text.length} 字
      </p>
      <pre className="field-pre">{source.text}</pre>
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
      {asking ? (
        <form
          className="cp-goal"
          onSubmit={(e) => {
            e.preventDefault();
            if (goal.trim()) void start();
          }}
        >
          <label className="form-field">
            <span>想让 DQX 用它做什么</span>
            <textarea rows={3} maxLength={5000} value={goal} onChange={(e) => setGoal(e.target.value)} placeholder={origin ? "比如：按标记的几段，列一张要确认的事" : "比如：按我选的时段排一下那天的安排"} />
          </label>
          <p className="sub">交给 DQX 后它马上开始整理，这段原文是新任务唯一的资料。</p>
          <div className="card-actions">
            <button className="btn btn-primary" disabled={!goal.trim() || sending}>
              {sending ? "正在交给 DQX…" : "开新任务"}
            </button>
            <button type="button" className="btn btn-quiet" disabled={sending} onClick={() => setAsking(false)}>
              先不用
            </button>
          </div>
        </form>
      ) : (
        <>
          {room && <p className="sub">放回「{name}」，DQX 会带上它重新整理那一页。</p>}
          {task && !room && <p className="sub">「{name}」已经有 8 份资料，放不下了。</p>}
          <div className="card-actions">
            {room && (
              <button className="btn btn-primary" disabled={sending} onClick={() => void attach(room)}>
                {sending ? "正在放回…" : "放回这件事"}
              </button>
            )}
            <button className={`btn ${room ? "btn-soft" : "btn-primary"}`} disabled={sending} onClick={() => setAsking(true)}>
              用它开新任务
            </button>
            {origin && (
              <button className="btn btn-quiet" disabled={sending} onClick={onAgain}>
                重新标记
              </button>
            )}
          </div>
        </>
      )}
    </section>
  );
}
