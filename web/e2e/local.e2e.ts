import { execFileSync } from "node:child_process";
import { expect, test, type Page } from "@playwright/test";

// Against scripts/dev.py through the Vite proxy: token "dev", fake model.

test.beforeAll(async ({ request }) => {
  const up = await request.get("http://localhost:8788/api/bots").catch(() => null);
  if (!up) throw new Error("Start the backend first: uv run python scripts/dev.py --fresh --port 8788");
});

/** SIGKILL the DQX that dev.py runs on 8788, and nothing else: the one listening there whose command is dqx.app.main. */
function killBackend() {
  const pids = execFileSync("lsof", ["-ti", "tcp:8788", "-sTCP:LISTEN"], { encoding: "utf8" }).split("\n").filter(Boolean);
  const dqx = pids.filter((pid) => execFileSync("ps", ["-o", "command=", "-p", pid], { encoding: "utf8" }).includes("dqx.app.main"));
  expect(dqx).toHaveLength(1);
  process.kill(Number(dqx[0]), "SIGKILL");
}

const API = "http://localhost:8788/api";
const AUTH = { Authorization: "Bearer dev" };

/** Each test starts from a quiet thread: deny open approvals, then wait for live Turns to end. */
test.beforeEach(async ({ request }) => {
  const live = new Set(["QUEUED", "RUNNING", "WAITING"]);
  await expect
    .poll(
      async () => {
        const snapshot = (await (await request.get(`${API}/sessions/main/snapshot`, { headers: AUTH })).json()) as {
          turns: { status: string }[];
          interactions: { id: string; kind: string }[];
        };
        for (const card of snapshot.interactions) {
          const answer = card.kind === "approval" ? { decision: "deny" } : { decision: "happened" };
          await request.post(`${API}/interactions/${card.id}/respond`, {
            headers: AUTH,
            data: { request_id: `settle-${card.id}`, answer },
          });
        }
        return snapshot.turns.filter((t) => live.has(t.status)).length;
      },
      { timeout: 60_000, intervals: [500] },
    )
    .toBe(0);
});

/** The backend keeps earlier replies, so look only at the first answer after this message. */
function replyTo(page: Page, text: string) {
  return page.locator(".row.user", { hasText: text }).locator(":scope ~ .row.assistant .bubble.assistant").first();
}

async function connect(page: Page) {
  await page.goto("/#/chat");
  await page.getByLabel("访问令牌").fill("dev");
  await page.getByRole("button", { name: "连接" }).click();
  await expect(page.getByText("已连接")).toBeVisible();
}

test("a wrong token returns to the token page", async ({ page }) => {
  await page.goto("/#/chat");
  await page.getByLabel("访问令牌").fill("wrong");
  await page.getByRole("button", { name: "连接" }).click();
  await expect(page.getByRole("alert")).toContainText("令牌不对");
});

test("deltas arrive piece by piece through the proxy", async ({ page }) => {
  await connect(page);

  // Record every length the streaming bubble shows before the message is committed.
  await page.evaluate(() => {
    const seen: number[] = [];
    (window as unknown as { seen: number[] }).seen = seen;
    new MutationObserver(() => {
      const caret = document.querySelector(".caret");
      const bubble = caret?.closest(".bubble");
      if (bubble?.textContent) seen.push(bubble.textContent.length);
    }).observe(document.body, { subtree: true, childList: true, characterData: true });
  });
  const text = `长 ${Date.now()}`;
  await page.getByRole("textbox", { name: "消息" }).fill(text);
  await page.getByRole("textbox", { name: "消息" }).press("Enter");
  await expect(replyTo(page, text).locator(".md h3").first()).toBeVisible({ timeout: 20_000 });
  await expect(page.locator(".caret")).toHaveCount(0, { timeout: 20_000 });

  const seen = await page.evaluate(() => (window as unknown as { seen: number[] }).seen);
  const steps = new Set(seen).size;
  console.log(`streaming bubble showed ${steps} distinct lengths`);
  expect(steps).toBeGreaterThan(10);
});

test("a message whose receipt is lost makes one Turn on the server", async ({ page, request }) => {
  await connect(page);
  const text = `只算一次 ${Date.now()}`;
  let first = true;
  // The request reaches the server, but the answer never reaches the page.
  await page.route("**/threads/main/turns", async (route) => {
    if (!first) return route.continue();
    first = false;
    await route.fetch();
    await route.abort("connectionreset");
  });
  await page.getByRole("textbox", { name: "消息" }).fill(text);
  await page.getByRole("textbox", { name: "消息" }).press("Enter");
  await expect(page.locator(".bubble.assistant").last()).toContainText(text, { timeout: 15_000 });

  const snapshot = await request.get("/api/sessions/main/snapshot", { headers: { Authorization: "Bearer dev" } });
  const { messages } = (await snapshot.json()) as { messages: { role: string; content: { text?: string }[] }[] };
  const sent = messages.filter((m) => m.role === "user" && m.content.some((b) => b.text === text));
  expect(sent).toHaveLength(1);
  await expect(page.locator(".bubble.user", { hasText: text })).toHaveCount(1);
});

test("a backend crash in the middle of a reply resumes through the proxy without losing or repeating anything", async ({ page }) => {
  // The second run starts only when the dead run's 30 s lease runs out, then streams for about 20 s.
  test.setTimeout(150_000);
  await connect(page);
  const text = `慢 崩溃 ${Date.now()}`;
  await page.getByRole("textbox", { name: "消息" }).fill(text);
  await page.getByRole("textbox", { name: "消息" }).press("Enter");
  const reply = replyTo(page, text);
  await expect(reply).toContainText("Step 03 of 20", { timeout: 15_000 });

  // The proxy loses its upstream mid-stream; dev.py restarts DQX a second later.
  killBackend();
  await expect(page.getByText("连不上服务器，正在重连。")).toBeVisible({ timeout: 10_000 });
  await expect(page.getByText("已连接")).toBeVisible({ timeout: 20_000 });
  // The half reply from before the crash is gone; DQX resumes when the dead run's 30 s lease runs out.
  await expect(page.locator(".caret")).toHaveCount(0);
  await expect(page.getByLabel("正在回")).toBeVisible();

  await expect(reply).toContainText("Step 20 of 20", { timeout: 60_000 });
  await expect(page.locator(".caret")).toHaveCount(0);
  // The second run streams the reply again from the start; the page shows it once.
  expect((await reply.innerText()).split("Step 01 of 20")).toHaveLength(2);
  await expect(page.locator(".bubble.user", { hasText: text })).toHaveCount(1);
  await expect(page.getByText("中途重启过")).toHaveCount(0);
});

test("a message sent while DQX waits for approval stays on screen as a steer", async ({ page }) => {
  await connect(page);
  await page.getByRole("textbox", { name: "消息" }).fill(`审批 ${Date.now()}`);
  await page.getByRole("textbox", { name: "消息" }).press("Enter");
  await expect(page.locator(".card-approval")).toBeVisible({ timeout: 20_000 });

  const steer = `改成周六 ${Date.now()}`;
  await page.getByRole("textbox", { name: "消息" }).fill(steer);
  await page.getByRole("textbox", { name: "消息" }).press("Enter");
  const bubble = page.locator(".bubble.user", { hasText: steer });
  await expect(bubble).toHaveCount(1);
  // Whether DQX has read it yet or not, the words stay, once, and survive a reload once read.
  await page.waitForTimeout(3_000);
  await expect(bubble).toHaveCount(1);
  await page.reload();
  await expect(page.getByText("已连接")).toBeVisible();
  await expect(page.locator(".bubble.user", { hasText: steer })).toHaveCount(1, { timeout: 15_000 });
});

/** Hand over a task from the form and wait for its first page. */
async function handOver(page: Page, goal: string, attach: () => Promise<void>) {
  await connect(page);
  await page.goto("/#/new");
  await page.getByRole("textbox", { name: "要办的事" }).fill(goal);
  await attach();
  await page.getByRole("button", { name: "交给 DQX" }).click();
  await expect(page).toHaveURL(/#\/task\//);
  await expect(page.getByRole("heading", { name: "整理结果" })).toBeVisible({ timeout: 20_000 });
}

test("a task is written by the server, worked on, and still there after a reload", async ({ page }) => {
  const goal = `比两份报价 ${Date.now()}`;
  const room = "湖滨 大床房 860 元/晚，含早";
  await handOver(page, goal, async () => {
    await page.getByRole("button", { name: "贴文字" }).click();
    await page.getByRole("textbox", { name: "文字" }).fill(room);
    await page.getByRole("button", { name: "加上" }).click();
  });
  await expect(page.getByRole("button", { name: `改「${room}」` })).toBeVisible();

  await page.getByRole("checkbox", { name: /核对资料和安排/ }).click();
  await expect(page.getByText("1/1")).toBeVisible();
  // Ticking a row is the owner's doing, not news.
  await expect(page.getByText("有变化")).toHaveCount(0);
  await page.getByRole("button", { name: `改「${room}」` }).click();
  await page.getByRole("textbox", { name: "内容" }).fill("我已经打电话问过了");
  await page.getByRole("button", { name: "存下" }).click();
  await expect(page.getByText("我已经打电话问过了")).toBeVisible();

  // DQX writes the page again and keeps what the owner did.
  await page.getByRole("textbox", { name: "消息" }).fill("只看含早的");
  await page.getByRole("textbox", { name: "消息" }).press("Enter");
  await expect(page.locator(".result-summary")).toHaveText("只看含早的", { timeout: 20_000 });
  await expect(page.getByText("我已经打电话问过了")).toBeVisible();
  await expect(page.getByText("1/1")).toBeVisible();

  await page.reload();
  await expect(page.locator(".result-summary")).toHaveText("只看含早的");
  await expect(page.getByText("我已经打电话问过了")).toBeVisible();

  await page.getByRole("button", { name: "收起来" }).click();
  await page.getByRole("button", { name: "放回来" }).click();
  await expect(page.getByRole("button", { name: "收起来" })).toBeVisible();
});

test("a new version of a followed file rewrites the page once", async ({ page, request }) => {
  const goal = `跟着报价单 ${Date.now()}`;
  const name = `报价-${Date.now()}.txt`;
  await handOver(page, goal, async () => {
    await page.getByLabel("选文件").setInputFiles({ name, mimeType: "text/plain", buffer: Buffer.from("尾款 3000 元") });
    await expect(page.getByRole("list", { name: "带上的资料" })).toContainText(name);
    await page.getByRole("checkbox", { name: /资料有变化时/ }).check();
  });
  await expect(page.getByText("尾款 3000 元").first()).toBeVisible();
  await page.getByRole("button", { name: /^消息/ }).click();
  await expect(page).toHaveURL(/#\/today$/);

  const { files } = (await (await request.get(`${API}/files`, { headers: AUTH })).json()) as { files: { ref: string; name: string; watched: boolean }[] };
  const file = files.find((f) => f.name === name);
  expect(file?.watched).toBe(true);
  const sent = await request.put(`${API}/files/${file?.ref}`, {
    headers: AUTH,
    data: { request_id: `put-${Date.now()}`, content: Buffer.from("尾款 3500 元").toString("base64") },
  });
  expect(sent.ok()).toBe(true);

  // The page waits on Today as a new result, and opens with the new number.
  await expect(page.getByRole("heading", { name: "有新结果" })).toBeVisible({ timeout: 30_000 });
  await page.getByRole("button", { name: new RegExp(goal) }).first().click();
  await expect(page.getByText("尾款 3500 元").first()).toBeVisible();
  await expect(page.getByText("有变化").first()).toBeVisible();
});
