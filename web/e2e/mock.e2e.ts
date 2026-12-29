import { expect, test, type Page } from "@playwright/test";

const box = (page: Page) => page.getByRole("textbox", { name: "消息" });

async function send(page: Page, text: string) {
  await box(page).fill(text);
  await box(page).press("Enter");
}

const assistant = (page: Page) => page.locator(".row.assistant .bubble.assistant");
const user = (page: Page) => page.locator(".bubble.user");

async function showList(page: Page) {
  const menu = page.getByRole("button", { name: /打开列表/ });
  if (await menu.isVisible()) await menu.click();
  await expect(page.locator(".rail")).toBeInViewport();
}

test.beforeEach(async ({ page }) => {
  await page.goto("/#/chat");
  // The compact shell hides the connection text on phones.
  await expect(page.getByText("已连接")).toBeAttached();
});

test("a restart in the middle of a reply leaves one whole answer", async ({ page }) => {
  await send(page, "重启一下");
  await expect(assistant(page)).toHaveText("Received: Welcome back, DQX!", { timeout: 15_000 });
  await expect(page.locator(".caret")).toHaveCount(0);
  await expect(assistant(page)).toHaveCount(1);
});

test("a ten-second outage loses nothing and repeats nothing", async ({ page }) => {
  await send(page, "断网前");
  await expect(assistant(page)).toHaveCount(1);
  await page.evaluate(() => {
    window.dqxMock?.offline(10_000);
    // The server keeps working while the page is cut off.
    window.dqxMock?.fromAnotherDevice("断网时另一台设备发的");
  });
  await expect(page.getByRole("status").filter({ hasText: "连不上服务器" })).toBeVisible();
  await page.waitForTimeout(10_100);
  // What a browser does when the network comes back.
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await expect(page.getByRole("status").filter({ hasText: "连不上服务器" })).toHaveCount(0, { timeout: 3_000 });
  await expect(page.getByText("已连接")).toBeAttached();
  await expect(user(page)).toHaveText(["断网前", "断网时另一台设备发的"]);
  await expect(assistant(page)).toHaveCount(2);
});

test("a retried message makes one Turn", async ({ page }) => {
  await page.evaluate(() => window.dqxMock?.loseNextReceipt());
  await send(page, "只发一次");
  await expect(assistant(page)).toHaveCount(1);
  await expect(user(page)).toHaveText(["只发一次"]);
  await expect(page.getByText("没发出去")).toHaveCount(0);
  expect(await page.evaluate(() => window.dqxMock?.turnCount())).toBe(1);
});

test("a failed Turn says why", async ({ page }) => {
  await send(page, "失败");
  await expect(page.getByRole("alert")).toContainText("这条没答完");
  await expect(page.getByRole("alert")).toContainText("Simulated rejection");
});

test("phone width and dark mode", async ({ page }, info) => {
  const shot = (name: string) => info.outputPath(name);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ colorScheme: "dark" });
  await send(page, "写长一点");
  await expect(page.locator(".md h3").first()).toBeVisible({ timeout: 15_000 });
  await expect(page.locator(".caret")).toHaveCount(0, { timeout: 15_000 });
  await send(page, "失败");
  await expect(page.getByRole("alert")).toBeVisible();
  await page.screenshot({ path: shot("phone-dark.png") });
  await page.emulateMedia({ colorScheme: "light" });
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.screenshot({ path: shot("desktop-light.png") });
});

test("the read needs no card and the send takes one answer on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await send(page, "请审批");
  const card = page.locator(".card-approval");
  await expect(card).toHaveCount(1, { timeout: 15_000 });
  await expect(card).toContainText("把邮件发给 hr@xinghe？");
  await expect(card).toContainText("收件人");
  await expect(card).toContainText("Friday at 10 AM Singapore time");
  await expect(card).toContainText("为什么问你");
  // The drawer's thread preview also says it but is off-screen on a phone; the owner must see it in the chat itself.
  await expect(page.locator(".chat").getByText("待确认").filter({ visible: true }).first()).toBeInViewport();
  const approve = card.getByRole("button", { name: "OK，发出去" });
  expect((await approve.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  // No sideways scroll anywhere on the page.
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
  // A double tap is one answer.
  await approve.dblclick();
  await expect(assistant(page)).toHaveText(["Sent your interview confirmation to hr@xinghe."], { timeout: 15_000 });
  await expect(page.locator(".card-approval")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
});

test("a card another device answered first turns read-only", async ({ page }) => {
  await send(page, "请审批");
  const card = page.locator(".card-approval");
  await expect(card).toHaveCount(1, { timeout: 15_000 });
  await page.evaluate(() => window.dqxMock?.answeredElsewhere());
  await card.getByRole("button", { name: "OK，发出去" }).click();
  await expect(card).toContainText("已经处理过");
  await expect(card.getByRole("button", { name: "OK，发出去" })).toBeDisabled();
});

test("the thread list opens as a drawer on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".rail")).not.toBeInViewport();
  await page.getByRole("button", { name: /打开列表/ }).click();
  await expect(page.locator(".rail")).toBeInViewport();
  await page.getByRole("button", { name: "关闭列表" }).click();
  await expect(page.locator(".rail")).not.toBeInViewport();
});

test("the message box grows with its text and clears after sending", async ({ page }) => {
  const before = (await box(page).boundingBox())?.height ?? 0;
  await box(page).fill("第一行\n第二行\n第三行\n第四行");
  await expect.poll(async () => (await box(page).boundingBox())?.height ?? 0).toBeGreaterThan(before * 2);
  await box(page).press("Enter");
  await expect(box(page)).toHaveValue("");
  await expect.poll(async () => (await box(page).boundingBox())?.height ?? 0).toBeLessThan(before * 1.5);
});

test("bots are added, share the work, and the mail waits for a nod", async ({ page }) => {
  await page.getByRole("button", { name: /^通讯录/ }).click();
  await page.getByRole("button", { name: "添加助手" }).click();
  await page.getByRole("button", { name: "全部加上" }).click();
  await page.getByRole("button", { name: /^消息/ }).click();
  // DQX, its five helpers and the group.
  await expect(page.locator(".rail .conv")).toHaveCount(7);
  await expect(page).toHaveURL(/#\/today$/);
  await send(page, "周五下午想约周老师聊合作，帮我准备一下。");
  const jobs = page.locator(".handout .job");
  await expect(jobs).toHaveCount(3, { timeout: 15_000 });
  await expect(page.locator(".handout .job-done")).toHaveCount(3, { timeout: 15_000 });
  await page.getByRole("button", { name: "等你确认 1 件事" }).click();
  await expect(page.getByRole("heading", { name: "把邮件发给 zhou@lab？" })).toBeVisible();
  await page.getByRole("button", { name: "OK，发出去" }).click();
  await expect(page.getByText("没有事在等你")).toBeVisible({ timeout: 15_000 });
});

test("a message DQX sends on its own is counted on 今天 while the owner is in the chat", async ({ page }) => {
  // Nothing recorded sends one, so it is put into the mock before the page reads its snapshot.
  await page.addInitScript(() => {
    let mock: Window["dqxMock"];
    Object.defineProperty(window, "dqxMock", {
      get: () => mock,
      set: (value: NonNullable<Window["dqxMock"]>) => {
        mock = value;
        const held = value as unknown as { server: { notifications: object } };
        held.server = { ...held.server, notifications: { n1: { id: "n1", item: null, title: "开票了", summary: "周六那场还有票。", source: null, reaction: null } } };
      },
    });
  });
  await page.reload();
  await expect(page.getByText("已连接")).toBeAttached();
  await showList(page);
  const today = page.getByRole("button", { name: /^今天\s*1$/ });
  await expect(today).toBeVisible();
  await today.click();
  await expect(page.getByText("周六那场还有票。")).toBeVisible();
});

/** Puts state no recording holds into the mock before the page reads its snapshot. */
async function withServer(page: Page, change: Record<string, unknown>) {
  await page.addInitScript((extra) => {
    let mock: Window["dqxMock"];
    Object.defineProperty(window, "dqxMock", {
      get: () => mock,
      set: (value: NonNullable<Window["dqxMock"]>) => {
        mock = value;
        const held = value as unknown as { server: Record<string, unknown> };
        held.server = { ...held.server, ...extra };
      },
    });
  }, change);
  await page.reload();
  await expect(page.getByText("已连接")).toBeAttached();
}

async function withBrowserCard(page: Page) {
  const turn = { id: "t1", session: "main", thread: "main", request_id: "x", status: "WAITING", wait: "interaction", runs: 1, error: null, created_at: 1, updated_at: 1 };
  // As the server sends it: no arguments.
  const card = { id: "c1", turn: "t1", execution_id: "c1", kind: "handoff", prompt: { name: "hand_over", reason: "要登录招聘站", url: "/api/browser/c1" }, deadline: null };
  await withServer(page, { turns: { t1: turn }, interactions: { c1: card } });
}

test("a bot asking for a login leads to its browser, from the chat and from 待确认", async ({ page }) => {
  await withBrowserCard(page);
  await expect(page.getByRole("link", { name: "接管浏览器" })).toBeVisible();
  await page.goto("/#/waiting/c1");
  await page.getByRole("link", { name: "接管浏览器" }).click();
  await expect(page.getByRole("heading", { name: "DQX 请你接手浏览器" })).toBeVisible();
  await expect(page.getByText("看不到画面，正在重试")).toBeVisible();
});

test("handing the browser back waits for the owner's text and the last key", async ({ page }) => {
  await withBrowserCard(page);
  await page.evaluate(() => {
    window.dqxMock!.browserInput = () => new Promise<void>((resolve) => {
      window.addEventListener("input-accepted", () => resolve(), { once: true });
      document.dispatchEvent(new Event("input-started"));
    });
  });
  await page.goto("/#/browser/c1");
  const give = page.getByRole("button", { name: "弄好了，交还" });
  await expect(give).toBeEnabled();
  await page.getByLabel("要打进网页的字").fill("updated");
  await expect(give).toBeDisabled();
  await page.getByRole("button", { name: "清空", exact: true }).click();
  await expect(give).toBeEnabled();
  const sent = page.evaluate(() => new Promise<void>((resolve) => document.addEventListener("input-started", () => resolve(), { once: true })));
  await page.getByRole("button", { name: "下一格" }).click();
  await sent;
  await expect(page.getByRole("button", { name: "回车" })).toBeDisabled();
  await expect(give).toBeDisabled();
  await page.evaluate(() => window.dispatchEvent(new Event("input-accepted")));
  await expect(give).toBeEnabled();
});

test("the line where the conversation was condensed opens to its summary", async ({ page }) => {
  await send(page, "早");
  await expect(page.getByRole("button", { name: "经过和花费" })).toBeVisible();
  await page.evaluate(() => {
    const mock = window.dqxMock as unknown as { log: { turn: string }[]; emitEvent(e: object): void };
    mock.emitEvent({ session: "main", thread: "main", turn: mock.log[0]?.turn, type: "context.compacted", data: { through: 1, summary: "主人想约周老师", tainted: false } });
  });
  await page.getByText("之前的对话已整理").click();
  await expect(page.getByText("主人想约周老师")).toBeVisible();
});

test("what a reply took opens from under it and closes with Escape", async ({ page }) => {
  await send(page, "早");
  await page.getByRole("button", { name: "经过和花费" }).click();
  const dialog = page.getByRole("dialog", { name: "经过和花费" });
  await expect(dialog.getByText("办完")).toBeVisible();
  await expect(dialog.getByText("想了一步")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("the owner makes a bot, edits it, mentions it in a group and removes it from contacts", async ({ page }) => {
  await page.getByRole("button", { name: /^通讯录/ }).click();
  await page.getByRole("button", { name: "添加助手" }).click();
  await page.getByRole("button", { name: "自己建一个" }).click();
  await expect(page.getByRole("button", { name: "建好" })).toBeDisabled();
  await page.getByLabel("叫什么").fill("论文 bot");
  await page.getByLabel(/管什么/).fill("找论文，读完说重点");
  await page.getByRole("button", { name: "建好" }).click();
  await expect(page.getByRole("heading", { name: "论文 bot" })).toBeVisible();
  await page.getByRole("button", { name: "编辑" }).click();
  await page.getByLabel(/管什么/).fill("找论文");
  await page.getByRole("button", { name: "存下" }).click();
  await expect(page.locator(".hello .sub")).toHaveText("找论文");

  await page.getByRole("button", { name: /^消息/ }).click();
  await showList(page);
  await page.getByRole("button", { name: /群聊/ }).click();
  await page.getByRole("button", { name: "开群" }).click();
  await box(page).pressSequentially("@论");
  await box(page).press("Enter");
  await box(page).pressSequentially("周五行吗");
  await box(page).press("Enter");
  await expect(user(page)).toHaveText(["@论文 bot 周五行吗"]);

  await page.getByRole("button", { name: /^通讯录/ }).click();
  const helpers = page.getByRole("group", { name: "助手", exact: true });
  const contact = helpers.getByRole("button", { name: /^论文 bot / });
  await contact.click();
  await page.getByRole("button", { name: "编辑" }).click();
  await page.getByRole("button", { name: "删掉", exact: true }).click();
  await page.getByRole("button", { name: "真的删掉" }).click();
  await expect(helpers.getByRole("button", { name: /^dqx / })).toBeVisible();
  await expect(contact).toHaveCount(0);
});

test("a task becomes a page the owner works on", async ({ page }) => {
  await page.goto("/#/new");
  await page.getByRole("textbox", { name: "要办的事" }).fill("下个月带爸妈去杭州三天，少走路");
  await page.getByRole("button", { name: "贴文字" }).click();
  await page.getByRole("textbox", { name: "文字" }).fill("湖滨 大床房 860 元/晚，含早");
  await page.getByRole("button", { name: "加上" }).click();
  await page.getByRole("button", { name: "交给 DQX" }).click();
  await expect(page).toHaveURL(/#\/task\//);
  await page.getByRole("button", { name: /^消息/ }).click();
  await expect(page.getByRole("heading", { name: "有新结果" })).toBeVisible();
  await page.getByRole("button", { name: /带爸妈去杭州/ }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("带爸妈去杭州，三天");

  await page.getByRole("radio", { name: /灵隐/ }).click();
  await expect(page.getByRole("radio", { name: /灵隐/ })).toBeChecked();
  await expect(page.getByRole("radio", { name: /湖滨/ })).not.toBeChecked();
  await page.getByRole("checkbox", { name: /高铁票/ }).click();
  await expect(page.getByText("1/2")).toBeVisible();

  await page.getByRole("button", { name: "改「第一天」" }).click();
  await page.getByRole("textbox", { name: "内容" }).fill("上午就到，先坐船。");
  await page.getByRole("button", { name: "存下" }).click();
  await expect(page.getByText("这行是你写的")).toBeVisible();

  await page.getByRole("textbox", { name: "消息" }).fill("第二天下午别闷在酒店");
  await page.getByRole("textbox", { name: "消息" }).press("Enter");
  await expect(page.getByText("下午去茶馆坐坐")).toBeVisible();
  await expect(page.getByText("上午就到，先坐船。")).toBeVisible();

  await page.getByRole("button", { name: /^文档/ }).click();
  await expect(page.getByRole("button", { name: /带爸妈去杭州/ })).toBeVisible();
});
// Keep this behind the mock. No real pairing URI or computer should enter a test or a recording.
test("the owner pairs a Mac, binds a bot and confirms a revoke in Settings", async ({ page }) => {
  await page.evaluate(() => {
    const backend = window.dqxMock!;
    const fallback = backend.call.bind(backend);
    let paired = false;
    backend.call = async <T,>(method: "GET" | "POST" | "DELETE", path: string, body?: unknown): Promise<T> => {
      if (path === "/computers/pairing" && method === "POST") {
        paired = true;
        return { uri: "dqx://pair?example=local", expires_at: Date.now() / 1000 + 600 } as T;
      }
      if (path === "/computers" && method === "GET") {
        return { computers: paired ? [{ id: "d-sample", name: "Mac", tools: ["noop"], online: true, runners: [{ id: "codex", available: true }] }] : [] } as T;
      }
      if (method === "DELETE" && path === "/computers/d-sample") {
        paired = false;
        return { revoked: true } as T;
      }
      return fallback(method, path, body);
    };
  });
  await page.goto("/#/settings");
  await page.locator(".set-nav").getByText("电脑").click();
  const section = page.locator("section.macs");
  const click = (name: string) => section.getByRole("button", { name, exact: true }).click();
  await click("展开");
  await expect(section.getByText(/还没有配对/)).toBeVisible();
  await click("生成配对链接");
  await expect(section.getByRole("textbox", { name: "配对链接" })).toHaveValue("dqx://pair?example=local");
  await click("收起");
  await click("展开");
  await expect(section.locator("textarea")).toHaveCount(0);
  await section.getByRole("combobox", { name: "执行方式" }).selectOption({ label: "Mac · sample · 由 Codex 处理" });
  await click("保存");
  await expect(section.getByText("已保存。")).toBeVisible();
  await page.goto("/#/chat");
  await expect(page.getByText(/切换期间留在 DQX 的对话/)).toBeVisible();
  await page.goto("/#/settings");
  await click("展开");
  await click("撤销");
  await click("留着");
  await click("刷新");
  await expect(section.getByText("在线", { exact: true })).toBeVisible();
  await click("撤销");
  // A confirmation opened before the refresh must respect the read in flight too.
  await page.evaluate(() => {
    const backend = window.dqxMock!;
    const before = backend.call.bind(backend);
    backend.call = async <T,>(method: "GET" | "POST" | "DELETE", path: string, body?: unknown): Promise<T> => {
      if (path === "/computers" && method === "GET") {
        await new Promise<void>((resolve) => window.addEventListener("allowRefresh", () => resolve(), { once: true }));
      }
      return before(method, path, body);
    };
  });
  await click("刷新");
  await expect(section.getByRole("button", { name: "确认撤销" })).toBeDisabled();
  await page.evaluate(() => window.dispatchEvent(new Event("allowRefresh")));
  await click("确认撤销");
  await expect(section.getByText(/已撤销/)).toBeVisible();
  await expect(section.getByText(/原设备可能已经撤销/)).toBeVisible();
  await section.getByRole("combobox", { name: "执行方式" }).selectOption({ label: "只用 DQX" });
  await click("保存");
  await expect(section.getByRole("combobox", { name: "执行方式" })).toHaveCount(0);
  await page.goto("/#/chat");
  await expect(page.getByText(/切换期间留在 DQX 的对话/)).toHaveCount(0);
});

test("team file access follows the chosen material when tasks are edited", async ({ page }) => {
  await page.evaluate(() => {
    const backend = window.dqxMock!;
    const create = backend.createTask.bind(backend);
    backend.createTask = (id, task) => {
      sessionStorage.setItem("submitted", JSON.stringify(task));
      return create(id, task);
    };
  });
  await page.goto("/#/new");
  const goal = page.getByRole("textbox", { name: "要办的事" });
  await goal.fill("对比周末天气 https://example.org/a");
  const teams = page.getByRole("combobox", { name: "请谁来做" });
  await teams.selectOption({ label: "周末出行小队" });
  const helper = page.getByRole("group", { name: /天气搭档/ });
  const add = async (value: string) => {
    await page.getByRole("button", { name: "贴文字" }).click();
    await page.getByRole("textbox", { name: "文字", exact: true }).fill(value);
    await page.getByRole("button", { name: "加上" }).click();
  };
  await add("临时记录");
  await add("天气预报");
  const forecast = helper.getByLabel("天气预报");
  await expect(forecast).not.toBeChecked();
  await forecast.check();
  await page.getByRole("button", { name: "拿掉临时记录" }).click();
  await add("私人备忘");
  await expect(forecast).toBeChecked();
  await expect(helper.getByLabel("私人备忘")).not.toBeChecked();
  await helper.getByLabel("https://example.org/a").check();
  await goal.fill("对比周末天气 https://example.org/b");
  const linked = helper.getByLabel("https://example.org/b");
  await expect(linked).not.toBeChecked();
  await linked.check();
  await page.getByRole("button", { name: "链接", exact: true }).click();
  await page.getByRole("textbox", { name: "链接" }).fill("https://example.org/b");
  await page.getByRole("button", { name: "加上" }).click();
  await expect(linked).toBeChecked();
  await linked.uncheck();
  await goal.press("Control+Enter");
  await expect(page).toHaveURL(/#\/task\//);
  expect(await page.evaluate(() => JSON.parse(sessionStorage.getItem("submitted")!))).toMatchObject({
    team: { mode: "page", helpers: ["member-8b2e47a6c1d3"], scope: { "member-8b2e47a6c1d3": [0] } },
    sources: [{ text: "天气预报" }, { text: "私人备忘" }, { url: "https://example.org/b" }],
    recipe: { name: "周末出行小队" },
  });
});

test("native Mac connection hides the secret and waits for an explicit tool grant", async ({ page }) => {
  await page.addInitScript(() => {
    let attempts = 0;
    Object.defineProperty(window, "webkit", { configurable: true, value: {
      messageHandlers: { dqx: { postMessage: async ({ type }: { type: string }) => {
        if (type !== "pair") return null;
        if (!attempts++) return false;
        document.documentElement.dataset.connected = "yes";
        return true;
      } } },
    } });
  });
  await page.reload();
  await expect(page.getByText("已连接")).toBeAttached();
  await page.evaluate(() => {
    const backend = window.dqxMock!;
    const fallback = backend.call.bind(backend);
    backend.call = async <T,>(method: "GET" | "POST" | "DELETE", path: string, body?: unknown): Promise<T> => {
      if (path === "/computers/pairing") {
        return { uri: "dqx://pair?host=d-sample&code=hidden", expires_at: Date.now() / 1000 + 600 } as T;
      }
      if (path === "/computers") {
        return { computers: document.documentElement.dataset.connected ? [{ id: "d-sample", name: "Studio", online: true, tools: ["noop"], runners: [] }] : [] } as T;
      }
      return fallback(method, path, body);
    };
  });
  await page.goto("/#/settings?mac");
  const panel = page.locator("section.macs");
  const pair = panel.getByRole("button", { name: "连接这台 Mac" });
  await pair.click();
  await expect(panel.getByText("已取消，尚未授权。")).toBeVisible();
  await expect(panel.locator("textarea")).toHaveCount(0);
  await pair.click();
  const allow = panel.getByRole("button", { name: "允许 DQX 使用这台 Mac" });
  await expect(allow).toBeVisible();
  await expect(panel.getByText(/已授权给/)).toHaveCount(0);
  await expect(panel.locator("textarea")).toHaveCount(0);
  await allow.click();
  await expect(panel.getByText(/已授权给/)).toBeVisible();
  await panel.getByRole("link", { name: "回到聊天" }).click();
  await expect(box(page)).toBeVisible();
});
