"use strict";
// Runs one arm's product browser code against a local headless Chromium.
// The product's container and its public-only proxy are left out: the simulated
// apps listen on localhost, which that proxy refuses. Every DQX arm shares this.
const fs = require("node:fs");
const net = require("node:net");
const { chromium, server, socket, timings } = JSON.parse(process.argv[2]);
const playwright = require(process.env.PLAYWRIGHT_CORE);
// The arm before the change has no list of steps.
const { browserActions, navigationGate, reply, withSteps = execute => execute } = require(server);

let acting = 0;
/** Adds the time spent inside Playwright's own input and navigation calls. */
function clock(prototype, ...methods) {
  for (const name of methods) {
    const original = prototype[name];
    prototype[name] = async function (...args) {
      const start = performance.now();
      try { return await original.apply(this, args); }
      finally { acting += performance.now() - start; }
    };
  }
}

(async () => {
  const browser = await playwright.chromium.launch({executablePath: chromium,
    args: ["--disable-quic", "--disable-background-networking"]});
  const context = await browser.newContext({viewport: {width: 1024, height: 768},
    acceptDownloads: false, serviceWorkers: "block"});
  context.setDefaultTimeout(5000);
  const page = await context.newPage();
  const of = object => Object.getPrototypeOf(object);
  clock(of(page), "goto");
  clock(of(page.locator("body")), "click", "fill", "selectOption");
  clock(of(await page.$("html")), "click", "fill", "selectOption");
  clock(of(page.mouse), "wheel");
  const execute = withSteps(await navigationGate(context, browserActions(context)));
  let queue = Promise.resolve();
  net.createServer(client => {
    let text = "";
    client.on("error", () => {});
    client.setEncoding("utf8").on("data", chunk => {
      text += chunk;
      if (!text.endsWith("\n")) return;
      // DQX's side of the socket names a bot and its hosts around the action.
      const { hosts, action } = JSON.parse(text);
      queue = queue.then(async () => {
        const start = performance.now();
        acting = 0;
        const answer = await reply(execute, JSON.stringify({...action, hosts}));
        fs.appendFileSync(timings, JSON.stringify({action: action.action,
          total: performance.now() - start, acting, chars: answer.length}) + "\n");
        client.end(answer);
      });
    });
  }).listen(socket, () => console.log(browser.version()));
  process.on("SIGTERM", async () => { await browser.close(); process.exit(0); });
})();
