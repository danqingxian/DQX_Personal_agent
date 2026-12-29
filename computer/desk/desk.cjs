"use strict";
// One child per isolated workspace tab. Stdin is a private pipe from DQX.
// The controller passes plain owner-selected text or chooses the local fixture.
// No remote document, script, login profile, or URL ever enters page.goto.
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { createInterface } = require("node:readline");
const { chromium } = require(process.argv[2]);
const { browserActions } = require("../server.cjs");
const { onPage } = require("./on-page.cjs");

const viewport = { width: 1024, height: 768 };
const LOOKUP = "查看可选时段";

function reader({ title, lines }) {
  document.title = title;
  document.querySelector("header strong").textContent = title;
  const article = document.querySelector("article");
  lines.forEach((line, n) => {
    const p = document.createElement("p");
    p.dataset.line = String(n + 1);
    p.textContent = line;
    if (/^https:\/\//.test(line)) p.className = "link";
    else if (line.length < 36 && !/[.!?。！？，]$/.test(line)) p.className = "heading";
    article.append(p);
  });
  article.addEventListener("click", (event) => {
    if (event.isTrusted && event.target.matches("p")) event.target.classList.toggle("pinned");
  });
}

// Adapted from DQX main's computer/cursor.py. Render the current point in a
// closed shadow root outside the body, never as a control or part of a quote.
function marker({ x, y, label }) {
  document.querySelector("dqx-cursor")?.remove();
  if (!label) return;
  const host = document.createElement("dqx-cursor");
  Object.assign(host.style, { all: "initial", position: "fixed", left: x + "px", top: y + "px",
    pointerEvents: "none", zIndex: "2147483647" });
  const root = host.attachShadow({ mode: "closed" });
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", "24");
  svg.setAttribute("height", "26");
  const arrow = document.createElementNS(svg.namespaceURI, "path");
  arrow.setAttribute("d", "M2 2 L2 20 L7 15 L11 24 L15 22 L11 14 L19 14 Z");
  arrow.setAttribute("stroke", "#292524");
  arrow.setAttribute("stroke-linejoin", "round");
  arrow.setAttribute("fill", "#FFE8A3");
  svg.append(arrow);
  const tag = document.createElement("div");
  Object.assign(tag.style, { position: "absolute", left: "19px", top: "19px",
    padding: "6px 12px", borderRadius: "8px", color: "#fff", background: "#292524",
    font: "600 16px/20px system-ui,sans-serif", whiteSpace: "nowrap",
    boxShadow: "0 2px 8px #0004", border: "2px solid #ffe8a3" });
  tag.textContent = "DQX · " + label;
  root.append(svg, tag);
  document.documentElement.append(host);
}

// A query is plain text. Never use it as markup, a locator, or a script.
function locate(query) {
  const lines = [...document.querySelectorAll("article p")];
  const normalize = text => text.toLocaleLowerCase().replace(/\s+/g, " ");
  const needle = normalize(query);
  const matches = lines.filter(p => normalize(p.textContent).includes(needle));
  const previous = document.querySelector("article p.match");
  previous?.classList.remove("match");
  if (!matches.length) return 0;
  const target = matches[(matches.indexOf(previous) + 1) % matches.length];
  target.classList.add("match");
  const header = document.querySelector("header").getBoundingClientRect();
  scrollBy(0, target.getBoundingClientRect().top - header.height - 6);
  return Number(target.dataset.line);
}

function currentView(isSample) {
  if (isSample) {
    const opened = document.querySelector(".entry input").checked;
    const selection = document.querySelector("input[name=time]:checked");
    return { opened, selection: selection?.getAttribute("aria-label") || "" };
  }
  const top = document.querySelector("header").getBoundingClientRect().bottom;
  const rows = [...document.querySelectorAll("article p")];
  const inView = rows.filter(row => {
    const r = row.getBoundingClientRect();
    // A clipped paragraph can contain text the owner never saw. Include it
    // only once its whole row is on screen, or the owner explicitly pins it.
    return r.top >= top - 1 && r.bottom <= innerHeight + 1;
  });
  return {
    text: inView.map(row => row.textContent).join("\n"),
    pins: rows.filter(row => row.classList.contains("pinned")).map(row => Number(row.dataset.line)),
    first: Number(inView.at(0)?.dataset.line), last: Number(inView.at(-1)?.dataset.line),
    y: scrollY, bottom: document.scrollingElement.scrollHeight - innerHeight,
  };
}

async function start(browser, data) {
  const context = await browser.newContext({
    viewport, offline: true, acceptDownloads: false, serviceWorkers: "block",
    permissions: [], locale: "zh-CN", timezoneId: "Asia/Tokyo",
  });
  context.setDefaultTimeout(4000);
  await context.route("**/*", route => route.abort("blockedbyclient"));
  const page = await context.newPage();
  const isSample = data.kind === "osaka";
  const html = readFileSync(join(__dirname, isSample ? "osaka.html" : "reader.html"), "utf8");
  await page.setContent(html);
  if (!isSample) await page.evaluate(reader, data);
  const act = browserActions(context);

  async function checked(command) {
    const reply = await act(command);
    if (reply.error) throw Error("Browser did not confirm the action.");
    return reply;
  }

  async function frame(command) {
    let shot, matched;
    if (command.action === "locate" && !isSample) {
      matched = await page.evaluate(locate, command.query);
    } else if (command.action === "click") {
      if (!command.user) throw Error("Owner control required.");
      shot = await checked({ action: "click", owner: true, x: command.x, y: command.y });
    } else if (command.action === "next" && isSample) {
      if (command.user) throw Error("Owner has control.");
      const before = await checked({ action: "read" });
      const lookup = before.text.split("\n").find(line => line.includes("] checkbox " + LOOKUP));
      if (!lookup) throw Error("Missing lookup button.");
      await checked({ action: "click", ref: lookup.match(/\[(\w+)\]/)[1] });
    } else if (command.action === "scroll" && !isSample) {
      const { y, bottom } = await page.evaluate(currentView, false);
      const expected = Math.min(bottom, Math.max(0, y + command.dy));
      if (expected !== y) {
        // A plain-text document can itself discuss login prompts. Scrolling
        // never interprets those words as a live form or an instruction.
        await page.mouse.wheel(0, command.dy);
        // Playwright dispatches the mouse wheel before Chromium paints the scroll.
        await page.waitForFunction(expectedY => Math.abs(scrollY - expectedY) < 1, expected);
      }
    }
    const info = await page.evaluate(currentView, isSample);
    let text = info.text;
    if (isSample) {
      // The owner reads the page's own words, without the agent's references.
      text = await page.locator("body").innerText();
      const label = command.user ? "" : !info.opened ? "查看时段" : info.selection ? "已读回" : "等你选";
      const point = { x: 761, y: info.opened ? 610 : 423, label };
      if (label) await page.mouse.move(point.x, point.y);
      await page.evaluate(marker, point);
    }
    shot ??= await checked({ action: "screenshot", owner: true });
    return { ...shot, ...info, text, matched, title: await page.title() };
  }
  return command => onPage(page, frame(command));
}

async function main() {
  // The broker's container drops every capability, so Chromium's own sandbox
  // cannot start there. The container is the sandbox, as for server.cjs.
  const contained = process.env.DQX_DESK_CONTAINER === "1";
  const browser = await chromium.launch({
    executablePath: process.argv[3], headless: true, chromiumSandbox: !contained, timeout: 30000,
    args: ["--disable-background-networking", "--disable-quic", "--disable-extensions",
      "--disable-sync", "--disable-component-update", "--host-resolver-rules=MAP * ~NOTFOUND",
      ...(contained ? ["--disable-dev-shm-usage"] : [])],
  });
  try {
    const requests = createInterface({ input: process.stdin, crlfDelay: Infinity });
    let frame;
    for await (const line of requests) {
      const command = JSON.parse(line);
      if (!frame) frame = await start(browser, command);
      const result = await frame(command);
      process.stdout.write(JSON.stringify(result) + "\n");
    }
  } finally {
    // Playwright handles a second close request by stopping its own process
    // group. Slow Chrome profile cleanup must not leave a browser behind.
    const stop = setTimeout(() => process.kill(process.pid, "SIGTERM"), 3000);
    stop.unref();
    await browser.close();
    clearTimeout(stop);
  }
}

main().catch(() => {
  // Playwright errors may include page text. Do not send it to desktop logs.
  process.exitCode = 1;
  process.stdin.destroy();
});
