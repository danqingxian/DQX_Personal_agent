import { useState } from "react";
import { Icon } from "../components/Icon";
import { confirmsOf, PLUGINS } from "../state/card";
import { useStoreState, type Store } from "../state/store";
import { Methods } from "./Helpers";
import { Page } from "./Page";
import type { Go } from "./Shell";

type Tab = "plugins" | "methods";
const TABS: [Tab, string][] = [
  ["plugins", "插件"],
  ["methods", "做法"],
];
const TAB_KEY = "dqx.plugins.tab";

/** What the helpers can reach (mail, calendar, web, browser) and the ways of working they learned from the owner. */
export function PluginsPage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const [tab, setTab] = useState<Tab>(() => TABS.find(([t]) => t === sessionStorage.getItem(TAB_KEY))?.[0] ?? "plugins");
  const pick = (t: Tab) => {
    setTab(t);
    sessionStorage.setItem(TAB_KEY, t);
  };
  return (
    <Page store={store} label="插件" onMenu={onMenu}>
      <h1>插件</h1>
      <div className="seg hp-tabs" role="group" aria-label="看哪一块">
        {TABS.map(([value, label]) => (
          <button key={value} aria-pressed={tab === value} onClick={() => pick(value)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "plugins" ? <Plugins store={store} /> : <Methods store={store} go={go} />}
    </Page>
  );
}

/**
 * Which plugins are set up, what each lets a helper do, and what it asks the owner first (from the
 * gate's own table). Set up means the main bot holds the tools, as 设置 › 能用什么 read it before:
 * the server starts it with the tools it has, and the others are given theirs from it. Whether a
 * login still works the page cannot see, so it says 配好了, not 已连接, and offers no sign-in button.
 */
export function Plugins({ store }: { store: Store }) {
  const tools = useStoreState(store, (s) => s.bots.find((b) => b.name === (s.threads.main?.bot ?? "dqx"))?.tools ?? []);
  const rows = PLUGINS.map(([name, pattern, what]) => {
    const own = tools.filter((t) => pattern.test(t));
    return { name, what, on: own.length > 0, asks: confirmsOf(own) };
  });
  const on = rows.filter((r) => r.on);
  const off = rows.filter((r) => !r.on);
  return (
    <section>
      {on.length === 0 && <p className="sub">还没有配好的插件。</p>}
      <ul className="plain">
        {on.map((r) => (
          <li className="set" key={r.name}>
            <span className="set-main">
              <strong>{r.name}</strong>
              <span className="sub">{r.what}</span>
              {r.asks && <span className="sub">{r.asks}先问你</span>}
            </span>
            <span className="job-tag job-done">
              <Icon name="check" size={15} />
              配好了
            </span>
          </li>
        ))}
      </ul>
      {off.length > 0 && <p className="sub plug-off">没配：{off.map((r) => r.name).join("、")}</p>}
    </section>
  );
}
