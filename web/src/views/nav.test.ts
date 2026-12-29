import { describe, expect, it } from "vitest";
import { PATH, TABS, parseRoute, tabOf, type Route } from "./Shell";

// Every page, and how the owner gets there from the tabs: the tab, then at most two more clicks.
// What is used every day is one click in; rarer pages sit one level under the page they belong to.
const ENTRY: Record<Route["page"], string> = {
  today: "消息",
  waiting: "消息 › 今天里的待确认",
  chat: "消息 › DQX",
  group: "消息 › 群聊",
  dm: "消息 › 助手那一行",
  bot: "通讯录 › 一位助手",
  browser: "消息 › 对话里的浏览器卡",
  helpers: "通讯录",
  add: "通讯录 › 添加助手",
  "new-bot": "通讯录 › 添加助手 › 自己建一个",
  share: "通讯录 › 一位助手 › 分享给朋友",
  engineer: "通讯录 › 工程师",
  jobs: "通讯录 › 工程师 › 办过的事",
  tasks: "文档",
  task: "文档 › 一页成果",
  new: "文档 › 新建 › 交给助手写一页",
  records: "文档 › 我记的一本",
  schedule: "定时任务",
  watch: "定时任务 › 盯一行",
  item: "定时任务 › 一件事项",
  plugins: "插件",
  settings: "设置",
  computer: "设置 › 电脑 › 服务器上的浏览器和你的 Mac",
};

const NAMES: Record<string, string> = Object.fromEntries([...TABS.map((t) => [t.tab, t.text]), ["settings", "设置"]]);
const SOURCES = import.meta.glob(["./*.tsx", "../components/*.tsx"], { query: "?raw", import: "default", eager: true }) as Record<string, string>;
const hashes = Object.fromEntries(Object.entries(PATH).map(([first, page]) => [page, first]));
const linked = (page: string) => Object.values(SOURCES).some((src) => src.includes(`page: "${page}"`) || src.includes(`#/${hashes[page] ?? page}/`));

describe("navigation", () => {
  const pages = [...new Set(Object.values(PATH))];

  it("every page sits under a tab and is at most three clicks away", () => {
    for (const page of pages) {
      const entry = ENTRY[page];
      expect(entry, page).toBeTruthy();
      const steps = entry.split(" › ");
      expect(steps.length, page).toBeLessThanOrEqual(3);
      expect(steps[0], page).toBe(NAMES[tabOf({ page } as Route)]);
    }
  });

  it("every page has a control that opens it", () => {
    for (const page of pages) expect(linked(page), page).toBe(true);
  });

  it("each tab opens a page under itself", () => {
    for (const t of TABS) expect(tabOf(t.home)).toBe(t.tab);
  });

  it("old addresses still open their page", () => {
    const old: [string, Route][] = [
      ["#/", { page: "today" }],
      ["#/today", { page: "today" }],
      ["#/chat", { page: "chat" }],
      ["#/waiting", { page: "waiting" }],
      ["#/waiting/c1", { page: "waiting", id: "c1" }],
      ["#/tasks", { page: "tasks" }],
      ["#/task/t1", { page: "task", id: "t1" }],
      ["#/new", { page: "new" }],
      ["#/records", { page: "records" }],
      ["#/records/r1", { page: "records", id: "r1" }],
      ["#/watch", { page: "watch" }],
      ["#/jobs", { page: "jobs" }],
      ["#/jobs/j1", { page: "jobs", id: "j1" }],
      ["#/helpers", { page: "helpers" }],
      ["#/computer", { page: "computer" }],
      ["#/settings", { page: "settings" }],
      ["#/group", { page: "group" }],
      ["#/new-bot", { page: "new-bot" }],
      ["#/bots/trip", { page: "bot", id: "trip" }],
      ["#/items/i1", { page: "item", id: "i1" }],
      ["#/browser/b1", { page: "browser", id: "b1" }],
      ["#/add", { page: "add" }],
      ["#/engineer", { page: "engineer" }],
      ["#/share/trip", { page: "share", id: "trip" }],
    ];
    for (const [hash, route] of old) expect(parseRoute(hash), hash).toEqual(route);
  });
});
