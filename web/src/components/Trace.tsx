import { useEffect, useRef, useState } from "react";
import type { Event } from "../api/types";
import { labelOf } from "../crew";
import { duration, readTrace, tokens, usd, type Trace } from "../state/trace";
import type { Store } from "../state/store";
import { Icon } from "./Icon";

/** A reply's queued event comes just before its first message; a few ids of slack reach it. */
const SLACK = 8;

/** The way to what a reply took. Read from the event log only when asked for. */
export function TraceLink({ store, turn, from }: { store: Store; turn: string; from: number }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button className="trace-link" onClick={() => setOpen(true)}>
        经过和花费
      </button>
      {open && <TraceDialog store={store} turn={turn} from={from} onClose={() => setOpen(false)} />}
    </>
  );
}

function TraceDialog({ store, turn, from, onClose }: { store: Store; turn: string; from: number; onClose: () => void }) {
  const box = useRef<HTMLDialogElement>(null);
  const [trace, setTrace] = useState<Trace | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => box.current?.showModal(), []);
  useEffect(() => {
    const stop = new AbortController();
    const events: Event[] = [];
    store.trace(turn, from - SLACK, (e) => events.push(e), stop.signal).then(
      () => !stop.signal.aborted && setTrace(readTrace(turn, events)),
      () => !stop.signal.aborted && setFailed(true),
    );
    return () => stop.abort();
  }, [store, turn, from, attempt]);
  return (
    <dialog
      ref={box}
      className="trace"
      aria-label="经过和花费"
      onClose={onClose}
      onClick={(e) => {
        if (e.target === box.current) box.current.close();
      }}
    >
      <div className="trace-body">
        <header className="section-head">
          <h2>经过和花费</h2>
          <button className="icon-btn" onClick={() => box.current?.close()} aria-label="关上">
            <Icon name="x" size={18} />
          </button>
        </header>
        {failed ? (
          <p className="card-state bad" role="alert">
            没读到。
            <button
              className="link-btn"
              onClick={() => {
                setFailed(false);
                setAttempt(attempt + 1);
              }}
            >
              再试一次
            </button>
          </p>
        ) : trace ? (
          <Read trace={trace} />
        ) : (
          <p className="sub" role="status">
            正在读…
          </p>
        )}
      </div>
    </dialog>
  );
}

function Read({ trace }: { trace: Trace }) {
  const sum = trace.spent.reduce((a, s) => ({ usd: a.usd + s.usd, input: a.input + s.input, cached: a.cached + s.cached, output: a.output + s.output }), {
    usd: 0,
    input: 0,
    cached: 0,
    output: 0,
  });
  return (
    <>
      <dl className="trace-sum">
        <div>
          <dt>花了</dt>
          <dd>
            {trace.partial && "至少 "}
            {usd(sum.usd)}
          </dd>
        </div>
        <div>
          <dt>前后</dt>
          <dd>{duration(trace.seconds)}</dd>
        </div>
        <div>
          <dt>读写</dt>
          <dd>{tokens(sum.input + sum.output)}</dd>
        </div>
      </dl>
      {sum.input > 0 && <p className="sub">读进去的有 {Math.round((sum.cached / sum.input) * 100)}% 是缓存，便宜很多。钱是按单价估的。</p>}
      {trace.spent.length > 1 && (
        <ul className="plain trace-split">
          {trace.spent.map((s) => (
            <li key={s.bot ?? ""}>
              <span>{s.bot ? labelOf(s.bot) : "它自己"}</span>
              <span className="sub">
                想了 {s.calls} 步 · {usd(s.usd)}
              </span>
            </li>
          ))}
        </ul>
      )}
      {trace.open.length > 0 && <p className="sub">派给 {trace.open.map(labelOf).join("、")} 的活当时还没办完，后来的花费没算在内。</p>}
      <ol className="plain trace-steps">
        {trace.steps.map((s) => (
          <li key={s.key} className={s.tone ? `tone-${s.tone}` : ""}>
            <time>{clock(s.at)}</time>
            <span className="trace-what">{s.text}</span>
            {s.detail && <span className="sub">{s.detail}</span>}
          </li>
        ))}
      </ol>
    </>
  );
}

function clock(at: number): string {
  return new Date(at * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}
