// A local restaurant with no deduplication. It survives the DQX worker's death.
"use strict";
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const path = require("node:path");
const { once } = require("node:events");
const { chromium } = require("../../web/node_modules/playwright");
const { browserActions } = require("../../computer/server.cjs");

const [, , folder, socket, scenario] = process.argv;
const filename = name => path.join(folder, name);
function record(log, row) {
  fs.appendFileSync(filename(log), JSON.stringify(row) + "\n", {flush: true});
}
const slots = ["17:00 · 2 位", "19:00 · 2 位", "19:00 · 4 位"];
const fixture = fs.readFileSync(path.join(__dirname, "restaurant.html"), "utf8")
  .replace("<!--slots-->", slots.map((slot, i) =>
    `<button aria-label="预约 ${slot}" data-slot="${i}"><b>${slot}</b>预约 ↗</button>`
  ).join(""));
const attempts = [];
const site = http.createServer((req, res) => {
  res.setHeader("Connection", "close");
  res.setHeader("Cache-Control", "no-store");
  if (req.method === "GET" && req.url === "/") {
    res.setHeader("Content-Type", "text/html; charset=utf-8");
    return res.end(fixture);
  }
  res.setHeader("Content-Type", "application/json");
  if (req.method === "GET" && req.url === "/attempt/1") {
    if (scenario === "offline") {
      res.statusCode = 503;
      return res.end('{"status":"unavailable"}');
    }
    return res.end(JSON.stringify(attempts[0] || {status: "pending"}));
  }
  const match = /^\/reserve\/([0-2])$/.exec(req.url);
  if (req.method !== "POST" || !match || req.headers.origin !== origin) {
    res.statusCode = 404;
    return res.end("{}");
  }
  const attempt = attempts.length + 1;
  const commit = attempt !== 1 || scenario !== "before";
  const result = {
    attempt, date: "12/31", slot: slots[Number(match[1])],
    status: commit ? "confirmed" : "closed_without_order",
    receipt: commit ? "SHIO-" + attempt : null,
  };
  attempts.push(result);
  // There is no asynchronous completion after a negative terminal receipt.
  if (commit) record("orders.jsonl", result);
  record("posts.jsonl", {...result, response: attempt === 1 ? "dropped" : "sent"});
  if (attempt === 1) return res.destroy();
  res.end(JSON.stringify(result));
});

let origin;
async function main() {
  site.listen(0, "localhost");
  await once(site, "listening");
  origin = "http://localhost:" + site.address().port;
  const browser = await chromium.launch({args: ["--disable-background-networking"]});
  try {
    const context = await browser.newContext({
      serviceWorkers: "block", acceptDownloads: false, viewport: {width: 960, height: 600},
    });
    // No navigation, assets or submissions outside this disposable server.
    await context.route("**/*", route => new URL(route.request().url()).origin === origin
      ? route.continue() : route.abort("blockedbyclient"));
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await page.goto(origin);
    const act = browserActions(context);
    const photo = name => page.screenshot({path: filename(name + ".png")});
    await photo("menu");

    async function step({action}) {
      if (!["read", "click"].includes(action.action) || "owner" in action)
        throw Error("Unexpected browser operation");
      const prior = attempts.length;
      let view = await act(action);
      if (action.action === "click" && !view.error) {
        // The button uses fetch. Record the page *after* the HTTP attempt settled.
        await page.waitForFunction(n => Number(document.body.dataset.finished) > n, prior);
        view = await act({action: "read"});
        await photo("click-" + attempts.length);
      }
      record("browser.jsonl", {action, view});
      return view;
    }
    const bridge = net.createServer(client => {
      let line = "";
      client.setEncoding("utf8");
      client.on("data", chunk => {
        line += chunk;
        if (!line.includes("\n")) return;
        client.removeAllListeners("data");
        step(JSON.parse(line)).then(result => client.end(JSON.stringify(result) + "\n"))
          .catch(error => { console.error(error); client.destroy(); });
      });
    });
    bridge.listen(socket);
    await once(bridge, "listening");
    console.log(JSON.stringify({port: site.address().port, chromium: browser.version()}));
    process.stdin.resume();
    await once(process.stdin, "end");
    bridge.close();
  } finally {
    await browser.close();
    site.close();
  }
}
main().catch(error => {console.error(error); process.exit(1);});
