import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNow } from "../components/Cards";
import { Face, GroupFace, Logo } from "../components/Face";
import { Icon } from "../components/Icon";
import { labelOf, memberOf } from "../crew";
import { inApp, notify, onFileChanged } from "../host";
import { askLine, conversations, dmOf, filtered, leadOf, shortTime, threadsOf, type Conversation, type Filter } from "../state/conversations";
import { seedRead, useReadMarks } from "../state/read";
import { GROUP } from "../state/reducer";
import { itemGroups, itemOfThread, unreacted, waitingElsewhere } from "../state/selectors";
import { useConnection, useStoreState, useTasks, type Connection, type Store } from "../state/store";
import { BotPage, NewBotPage } from "./Bot";
import { BrowserPage } from "./Browser";
import { Chat } from "./Chat";
import { GroupPage } from "./Group";
import { ItemHead } from "./Items";
import { Page } from "./Page";
import { Settings } from "./Settings";
import { TaskPage } from "./Task";
import { DocsPage } from "./Docs";
import { NewTaskPage } from "./Tasks";
import { Today } from "./Today";
import { Waiting } from "./Waiting";
import { AddPage, SharePage } from "./Helpers";
import { ContactsList, EngineerCard } from "./Contacts";
import { PluginsPage } from "./Plugins";
import { SchedulePage } from "./Schedule";
import { WatchPage } from "./Watch";
import { RecordsPage } from "./Records";
import { ComputerPage } from "./Computer";
import { EngineeringPage } from "./Engineering";

const THREAD = "main";

export type Route =
  | { page: "today" | "chat" | "settings" | "group" | "new-bot" | "new" | "tasks" | "watch" | "helpers" | "computer" | "schedule" | "plugins" | "add" | "engineer"; id?: undefined }
  | { page: "jobs" | "records" | "share"; id?: string }
  | { page: "waiting"; id?: string }
  | { page: "bot" | "dm" | "item" | "browser" | "task"; id: string };
export type Go = (route: Route) => void;

export const PATH: Record<string, Route["page"]> = { today: "today", new: "new", tasks: "tasks", task: "task", chat: "chat", waiting: "waiting", settings: "settings", bots: "bot", dm: "dm", items: "item", group: "group", "new-bot": "new-bot", browser: "browser", jobs: "jobs", records: "records", watch: "watch", helpers: "helpers", computer: "computer", schedule: "schedule", plugins: "plugins", add: "add", engineer: "engineer", share: "share" };

/** The six places on the left, as in WeChat: each old page lives under one of them (docs/M5.md §6 step 4). */
export type Tab = "messages" | "contacts" | "docs" | "schedule" | "plugins" | "settings";
export const TABS: { tab: Tab; text: string; icon: string; home: Route }[] = [
  { tab: "messages", text: "消息", icon: "chat", home: { page: "today" } },
  { tab: "contacts", text: "通讯录", icon: "person", home: { page: "helpers" } },
  { tab: "docs", text: "文档", icon: "file", home: { page: "tasks" } },
  { tab: "schedule", text: "定时任务", icon: "clock", home: { page: "schedule" } },
  { tab: "plugins", text: "插件", icon: "grid", home: { page: "plugins" } },
];

export function tabOf(route: Route): Tab {
  switch (route.page) {
    case "today":
    case "waiting":
    case "chat":
    case "dm":
    case "group":
    case "browser":
      return "messages";
    case "bot":
    case "helpers":
    case "add":
    case "engineer":
    case "share":
    case "new-bot":
    case "jobs":
      return "contacts";
    case "tasks":
    case "task":
    case "new":
    case "records":
      return "docs";
    case "schedule":
    case "watch":
    case "item":
      return "schedule";
    case "plugins":
      return "plugins";
    case "settings":
    case "computer":
      return "settings";
  }
}

/** `#/items/<id>` names an item, so a reload or a shared link lands back on it. Anything unknown is the first page. */
export function parseRoute(hash: string): Route {
  const [, first = "", id = ""] = /^#\/([^/?#]*)(?:\/([^/?#]+))?/.exec(hash) ?? [];
  const page = PATH[first];
  if (page === "bot" || page === "dm" || page === "item" || page === "browser" || page === "task") return id ? { page, id: decodeURIComponent(id) } : { page: "today" };
  if (page === "waiting" || page === "jobs" || page === "records" || page === "share") return id ? { page, id: decodeURIComponent(id) } : { page };
  return { page: page ?? "today" };
}

function hashOf(route: Route): string {
  const first = Object.keys(PATH).find((key) => PATH[key] === route.page) ?? "";
  return `#/${first}${route.id ? `/${encodeURIComponent(route.id)}` : ""}`;
}

/** The list on the left, and the page it points at. */
export function Shell({ store }: { store: Store }) {
  const [route, setRoute] = useState(() => parseRoute(location.hash));
  const [drawer, setDrawer] = useState(false);
  useEffect(() => {
    const sync = () => setRoute(parseRoute(location.hash));
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  const go = useCallback<Go>((next) => {
    location.hash = hashOf(next);
    setDrawer(false);
  }, []);
  useHost(store);
  const tab = tabOf(route);
  // 消息 and 通讯录 have a list beside the page. On a phone 消息's list is a drawer, and 通讯录's is its first page.
  const listed = tab === "messages" || tab === "contacts";
  const menu = useCallback(() => (tab === "contacts" ? go({ page: "helpers" }) : setDrawer(true)), [tab, go]);
  return (
    <div className={`app ${listed ? "listed" : ""} ${route.page === "helpers" ? "contacts-home" : ""}`}>
      <TabRail store={store} tab={tab} go={go} />
      {tab === "contacts" ? (
        <ContactsList store={store} route={route} go={go} drawer={false} onClose={() => setDrawer(false)} />
      ) : (
        <ChatList store={store} route={route} go={go} drawer={drawer} onClose={() => setDrawer(false)} />
      )}
      {drawer && <div className="scrim" onClick={() => setDrawer(false)} aria-hidden="true" />}
      <Content store={store} route={route} go={go} onMenu={menu} />
    </div>
  );
}

function Content({ store, route, go, onMenu }: { store: Store; route: Route; go: Go; onMenu: () => void }) {
  switch (route.page) {
    case "today":
      return <Today store={store} go={go} onMenu={onMenu} />;
    case "waiting":
      return <Waiting store={store} id={route.id} go={go} onMenu={onMenu} />;
    case "new":
      return <NewTaskPage store={store} go={go} onMenu={onMenu} />;
    case "tasks":
      return <DocsPage key="all" store={store} go={go} onMenu={onMenu} />;
    case "task":
      return <TaskPage key={route.id} store={store} id={route.id} go={go} onMenu={onMenu} />;
    case "settings":
      return <Settings key={location.hash} store={store} go={go} onMenu={onMenu} />;
    case "jobs":
      return <EngineeringPage key={route.id ?? ""} store={store} id={route.id} go={go} onMenu={onMenu} />;
    case "records":
      return route.id ? <RecordsPage key={route.id} store={store} id={route.id} go={go} onMenu={onMenu} /> : <DocsPage key="mine" store={store} go={go} onMenu={onMenu} who="mine" />;
    case "watch":
      return <WatchPage store={store} go={go} onMenu={onMenu} />;
    case "helpers":
      return <LeadCard store={store} go={go} onMenu={onMenu} />;
    case "add":
      return <AddPage store={store} go={go} onMenu={onMenu} />;
    case "engineer":
      return <EngineerCard store={store} go={go} onMenu={onMenu} />;
    case "share":
      return <SharePage store={store} bot={route.id} onMenu={onMenu} />;
    case "computer":
      return <ComputerPage store={store} go={go} onMenu={onMenu} />;
    case "schedule":
      return <SchedulePage store={store} go={go} onMenu={onMenu} />;
    case "plugins":
      return <PluginsPage store={store} go={go} onMenu={onMenu} />;
    case "group":
      return <GroupPage store={store} go={go} onMenu={onMenu} />;
    case "new-bot":
      return <NewBotPage store={store} go={go} onMenu={onMenu} />;
    case "browser":
      return <BrowserPage key={route.id} store={store} id={route.id} go={go} onMenu={onMenu} />;
    case "bot":
      return <BotPage key={route.id} store={store} name={route.id} go={go} onMenu={onMenu} />;
    case "dm":
      return <DirectChat key={route.id} store={store} bot={route.id} go={go} onMenu={onMenu} />;
    case "item":
      return <ItemPage store={store} id={route.id} onBack={() => go({ page: "schedule" })} onMenu={onMenu} />;
    case "chat":
      return <MainChat store={store} go={go} onMenu={onMenu} />;
  }
}

/** 通讯录 opens on the main bot's card, as the first contact in the list. */
function LeadCard({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const lead = useStoreState(store, leadOf);
  return <BotPage key={lead} store={store} name={lead} go={go} onMenu={onMenu} />;
}

/** Where a thread merged into a chat lives: an item's page, or 定时任务 for a timer's or a watch's own thread. */
function useTaskLink(store: Store, go: Go): (thread: string) => (() => void) | undefined {
  return useCallback(
    (thread: string) => {
      const s = store.getState();
      const item = itemOfThread(s, thread);
      if (item) return () => go({ page: "item", id: item.id });
      const scheduled = Object.values(s.timers).some((t) => t.thread === thread) || Object.values(s.watches).some((w) => w.thread === thread);
      return scheduled ? () => go({ page: "schedule" }) : undefined;
    },
    [store, go],
  );
}

/** A bot's other threads, as a stable list: its items, timers and the work handed to it. */
function useAlso(store: Store, bot: string): string[] {
  const joined = useStoreState(store, (s) => threadsOf(s, bot, leadOf(s)).slice(1).join("\n"));
  return useMemo(() => (joined ? joined.split("\n") : []), [joined]);
}

function MainChat({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const lead = useStoreState(store, leadOf);
  const also = useAlso(store, lead);
  const taskLink = useTaskLink(store, go);
  return (
    <Chat
      store={store}
      thread={THREAD}
      name="DQX"
      chat={THREAD}
      also={also}
      onAsks={() => go({ page: "waiting" })}
      onWaiting={() => go({ page: "waiting" })}
      onSchedule={() => go({ page: "schedule" })}
      onTask={taskLink}
      onMenu={onMenu}
    />
  );
}

/** A helper's own chat with the owner. */
function DirectChat({ store, bot, go, onMenu }: { store: Store; bot: string; go: Go; onMenu: () => void }) {
  const lead = useStoreState(store, leadOf);
  const also = useAlso(store, bot);
  const taskLink = useTaskLink(store, go);
  const known = useStoreState(store, (s) => !s.loaded || s.bots.length === 0 || s.bots.some((b) => b.name === bot));
  if (!known) {
    return (
      <Page store={store} label="找不到这位助手" onMenu={onMenu}>
        <h1>找不到这位助手</h1>
      </Page>
    );
  }
  const thread = dmOf(bot, lead);
  const label = labelOf(bot);
  return (
    <Chat
      store={store}
      thread={thread}
      name={label}
      bot={bot === lead ? null : bot}
      chat={thread}
      also={also}
      onAsks={() => go({ page: "waiting" })}
      onSchedule={() => go({ page: "schedule" })}
      onTask={taskLink}
      onMenu={onMenu}
      placeholder={`发消息给 ${label}`}
    />
  );
}

/** One item's own thread, with its stage and controls on top. */
function ItemPage({ store, id, onBack, onMenu }: { store: Store; id: string; onBack: () => void; onMenu: () => void }) {
  const item = useStoreState(store, (s) => s.items[id]);
  const loaded = useStoreState(store, (s) => s.loaded);
  if (!item) {
    return (
      <main className="chat">
        <header className="chat-head">
          <button className="icon-btn menu-btn" onClick={onMenu} aria-label="打开列表">
            <Icon name="panel" size={20} />
          </button>
          <div className="chat-title">
            <div className="chat-name">{loaded ? "找不到这件事" : "正在打开…"}</div>
          </div>
        </header>
        {loaded && (
          <div className="empty-chat">
            <p>它可能已被清理，或者链接不对。</p>
            <button className="btn btn-outline btn-tall" onClick={onBack}>
              回到定时任务
            </button>
          </div>
        )}
      </main>
    );
  }
  const ended = item.status === "done" || item.status === "dropped";
  return (
    <Chat
      key={item.thread}
      store={store}
      thread={item.thread}
      name={item.title}
      onMenu={onMenu}
      head={<ItemHead store={store} item={item} onBack={onBack} />}
      {...(ended ? { closedNote: item.status === "done" ? "这件事已完成，不再接收消息。" : "这件事已放弃，不再接收消息。" } : {})}
    />
  );
}

const CONNECTION: Record<Connection, string> = {
  connecting: "连接中",
  live: "已连接",
  offline: "重连中",
  broken: "已停止同步",
};

/** The six places, narrow, on the far left. */
function TabRail({ store, tab, go }: { store: Store; tab: Tab; go: Go }) {
  const state = useStoreState(store, (s) => s);
  const connection = useConnection(store);
  const news = useTasks(store).list.filter((t) => t.unread).length;
  const marks = useReadMarks();
  const unread = useMemo(() => conversations(state, marks).reduce((n, c) => n + c.unread, 0), [state, marks]);
  const count: Record<Tab, number> = {
    messages: waitingElsewhere(state, "").length + unreacted(state).length + unread,
    contacts: 0,
    docs: news,
    schedule: itemGroups(state).waiting.length,
    plugins: 0,
    settings: 0,
  };
  return (
    <nav className="tabs" aria-label="导航">
      <span className="tabs-mark">
        <Logo height={20} />
      </span>
      {TABS.map((t) => (
        <TabButton key={t.tab} on={tab === t.tab} text={t.text} icon={t.icon} count={count[t.tab]} onClick={() => go(t.home)} />
      ))}
      <span className="tabs-gap" />
      <TabButton on={tab === "settings"} text="设置" icon="gear" onClick={() => go({ page: "settings" })} />
      <span className={`conn ${connection}`} role="status" title={CONNECTION[connection]}>
        <span className="conn-text">{CONNECTION[connection]}</span>
      </span>
    </nav>
  );
}

function TabButton({ on, text, icon, count = 0, onClick }: { on: boolean; text: string; icon: string; count?: number; onClick: () => void }) {
  return (
    <button className="tab" aria-current={on ? "page" : undefined} onClick={onClick}>
      <Icon name={icon} size={22} />
      <span>{text}</span>
      {count > 0 && <span className="tab-count">{count > 99 ? "99+" : count}</span>}
    </button>
  );
}

const FILTERS: [Filter, string][] = [
  ["all", "全部"],
  ["asks", "待确认"],
  ["unread", "未读"],
];
const FILTER_KEY = "dqx.chats.filter";

/** Everyone the owner talks to, beside the chat; on a phone, a drawer. */
function ChatList({ store, route, go, drawer, onClose }: { store: Store; route: Route; go: Go; drawer: boolean; onClose: () => void }) {
  const state = useStoreState(store, (s) => s);
  const marks = useReadMarks();
  const list = useMemo(() => conversations(state, marks), [state, marks]);
  const [filter, setFilter] = useState<Filter>(() => FILTERS.find(([f]) => f === sessionStorage.getItem(FILTER_KEY))?.[0] ?? "all");
  useEffect(() => {
    if (state.loaded) for (const c of list) seedRead(c.key, c.key === GROUP ? state.timeline.length : c.last);
  }, [state.loaded, state.timeline.length, list]);
  const pick = (f: Filter) => {
    setFilter(f);
    sessionStorage.setItem(FILTER_KEY, f);
  };
  const lead = leadOf(state);
  const shown = filtered(list, filter);
  // Times in the list only need the day right, so the clock is read once.
  const now = useNow(false);
  const target = (c: Conversation): Route => (c.bot === null ? { page: "group" } : c.bot === lead ? { page: "chat" } : { page: "dm", id: c.bot });
  const isOn = (c: Conversation) => (c.bot === null ? route.page === "group" : c.bot === lead ? route.page === "chat" : route.page === "dm" && route.id === c.bot);
  return (
    <aside className={`rail ${drawer ? "open" : ""}`} aria-label="消息">
      <div className="rail-head">
        <strong className="rail-title">消息</strong>
        <button className="icon-btn drawer-close" onClick={onClose} aria-label="关闭列表">
          <Icon name="x" size={18} />
        </button>
      </div>
      <div className="seg chat-filter" role="group" aria-label="看哪些">
        {FILTERS.map(([f, text]) => (
          <button key={f} aria-pressed={filter === f} onClick={() => pick(f)}>
            {text}
          </button>
        ))}
      </div>
      <div className="rail-body">
        <div className="rail-group">
          {filter === "all" && <NavRow on={route.page === "today"} onClick={() => go({ page: "today" })} text="今天" count={unreacted(state).length} />}
          {shown.map((c) => (
            <ConversationRow key={c.key} c={c} lead={lead} members={state.group?.members ?? state.bots.map((b) => b.name)} on={isOn(c)} now={now} onClick={() => go(target(c))} />
          ))}
          {shown.length === 0 && <p className="rail-none">{filter === "asks" ? "没有要你确认的" : "都读过了"}</p>}
        </div>
      </div>
    </aside>
  );
}

function NavRow({ on, onClick, text, count = 0 }: { on: boolean; onClick: () => void; text: string; count?: number }) {
  return (
    <button className="nav-row" aria-current={on ? "page" : undefined} onClick={onClick}>
      <span>{text}</span>
      {count > 0 && <span className="nav-count">{count}</span>}
    </button>
  );
}

/** One chat: who, when, the last thing said or what waits for the owner, and how many are new. */
function ConversationRow({ c, lead, members, on, now, onClick }: { c: Conversation; lead: string; members: string[]; on: boolean; now: number; onClick: () => void }) {
  const ask = c.asks[0];
  const line = ask ? `[待确认] ${askLine(ask)}` : c.doing === "working" ? "正在回…" : c.preview || (c.bot ? memberOf(c.bot).line : "");
  return (
    <button className="conv" aria-current={on ? "page" : undefined} onClick={onClick}>
      {c.bot === null ? (
        <GroupFace members={members} lead={lead} />
      ) : (
        <Face bot={c.bot === lead ? null : c.bot} size={44} />
      )}
      <span className="conv-main">
        <span className="conv-top">
          <strong>{c.name}</strong>
          {c.at !== null && <span className="conv-time">{shortTime(c.at, now)}</span>}
        </span>
        <span className="conv-bottom">
          <span className={`conv-line ${ask ? "amber" : ""}`}>{line}</span>
          {c.unread > 0 && <span className="conv-count">{c.unread > 99 ? "99+" : c.unread}</span>}
        </span>
      </span>
    </button>
  );
}

/** Inside the Mac app: followed files are sent on, and what needs the owner is announced by the system. */
function useHost(store: Store): void {
  const state = useStoreState(store, (s) => s);
  const connection = useConnection(store);
  const { list, loaded } = useTasks(store);
  const told = useRef<Set<string> | null>(null);
  useEffect(() => onFileChanged((ref, content) => store.tasks.update(ref, content)), [store]);
  useEffect(() => {
    if (!inApp || (!told.current && (!loaded || connection !== "live"))) return;
    const now = [
      ...waitingElsewhere(state, "").map(({ card }) => ({ id: card.id, text: "有一件事等你点头", route: `#/waiting/${encodeURIComponent(card.id)}` })),
      ...unreacted(state).map((n) => ({ id: n.id, text: "DQX 有事跟你说", route: "#/today" })),
      ...list.filter((t) => t.unread).map((t) => ({ id: `${t.id}:${t.edition}`, text: "有一件任务更新了", route: `#/task/${encodeURIComponent(t.id)}` })),
    ];
    // What was already there when the window opened is on the page; only news is announced.
    if (told.current) for (const n of now) if (!told.current.has(n.id)) notify(n.id, n.text, n.route);
    told.current = new Set([...(told.current ?? []), ...now.map((n) => n.id)]);
  }, [state, list, loaded, connection]);
}
