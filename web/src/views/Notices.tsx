import { useCallback, useEffect, useState } from "react";
import { safeText } from "../state/describe";
import { requestId, type Store } from "../state/store";

interface Rules {
  quiet_start: number;
  quiet_end: number;
  limit: number;
  lead: number;
}
interface Listing {
  rules: Rules;
  timezone: string;
  sources: { source: string; title: string; effect: "now" | "digest" | "drop" }[];
}

const HOURS = Array.from({ length: 24 }, (_, h) => h);
const LIMITS = [0, 1, 2, 3, 5, 8, 10, 20, 50];
const LEADS: [number, string][] = [[0, "不提前"], [15, "15 分钟"], [30, "30 分钟"], [60, "1 小时"], [120, "2 小时"], [240, "4 小时"], [720, "12 小时"]];
const EFFECT = { now: "你说过有用，会直接提醒", digest: "你说过没用，改放早报里", drop: "你说过不要，不再提醒" };

/** A value set some other way stays on offer instead of showing as the nearest one. */
const including = (values: number[], value: number) => [...new Set([...values, value])].sort((a, b) => a - b);

/** When DQX may speak up by itself, and what the owner's own answers have already changed. */
export function Notices({ store }: { store: Store }) {
  const [listing, setListing] = useState<Listing | null>(null);
  const [note, setNote] = useState("");
  const load = useCallback(() => store.call<Listing>("GET", "/notifications/rules").then(setListing, () => setNote("没读到。")), [store]);
  useEffect(() => void load(), [load]);
  const change = async (rules: Partial<Rules>) => {
    if (!listing) return;
    setNote("");
    setListing({ ...listing, rules: { ...listing.rules, ...rules } });
    try {
      await store.call("PATCH", "/notifications/rules", { request_id: requestId(), rules });
      setNote("已保存。");
    } catch {
      setNote("没保存上，再试一次。");
      await load();
    }
  };
  if (!listing) return <p className="sub">{note || "…"}</p>;
  const { rules, sources } = listing;
  const quiet = rules.quiet_start !== rules.quiet_end;
  const hour = (label: string, key: "quiet_start" | "quiet_end") => (
    <select aria-label={label} value={rules[key]} onChange={(e) => void change({ [key]: Number(e.target.value) })}>
      {HOURS.map((h) => (
        <option key={h} value={h}>{`${h}:00`}</option>
      ))}
    </select>
  );
  return (
    <section>
      <ul className="plain">
        <li className="set">
          <span className="set-main">
            <strong>免打扰</strong>
            <span className="sub">{quiet ? "这段时间里不响。等不到结束就来不及的事，会赶在最后时刻前叫你。" : "起止相同，等于不设。"}</span>
          </span>
          <span className="set-actions set-picks">
            {hour("免打扰开始", "quiet_start")}
            <span>到</span>
            {hour("免打扰结束", "quiet_end")}
          </span>
        </li>
        <li className="set">
          <span className="set-main">
            <strong>一天最多提醒</strong>
            <span className="sub">超过的放进第二天的早报。</span>
          </span>
          <span className="set-actions set-picks">
            <select aria-label="一天最多提醒" value={rules.limit} onChange={(e) => void change({ limit: Number(e.target.value) })}>
              {including(LIMITS, rules.limit).map((n) => (
                <option key={n} value={n}>{n === 0 ? "都放早报" : `${n} 次`}</option>
              ))}
            </select>
          </span>
        </li>
        <li className="set">
          <span className="set-main">
            <strong>有时限的事，至少提前</strong>
            <span className="sub">给你留出去做的时间。</span>
          </span>
          <span className="set-actions set-picks">
            <select aria-label="提前多久" value={rules.lead} onChange={(e) => void change({ lead: Number(e.target.value) })}>
              {including(LEADS.map(([m]) => m), rules.lead).map((m) => (
                <option key={m} value={m}>{LEADS.find(([x]) => x === m)?.[1] ?? `${m} 分钟`}</option>
              ))}
            </select>
          </span>
        </li>
      </ul>
      <p className="sub" role="status">
        {note || `按 ${listing.timezone} 的时间算。`}
      </p>
      <h3 className="set-next">你的反馈改变了什么</h3>
      {sources.length === 0 ? (
        <p className="sub">还没有。对提醒点「有用」或「没用」，同一来源说法一致三次以上，就会照着调整。三十天前的不算。</p>
      ) : (
        <ul className="plain">
          {sources.map((s) => (
            <li key={s.source} className="set">
              <span className="set-main">
                <strong>{safeText(s.title)}</strong>
                <span className="sub">{EFFECT[s.effect]}</span>
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
