"use strict";
require("node:dns").setDefaultResultOrder("ipv4first");
const fs = require("node:fs");
const { randomInt } = require("node:crypto");
const net = require("node:net");
const { outline, carry, changes } = require("./outline.cjs");

const bridge = process.env.BRIDGE || "/bridge";
const profile = process.env.PROFILE || "/profile/state";
const viewport = { width: 1024, height: 768 };
// Fields the agent may not fill in.
const protectedNames = /pass ?word|passcode|\bpass code|\botp\d*\b|one.time.(code|pass)|captcha|verification code|验证码|密码|口令|人机验证/i;
// Fields whose value it may not see either way. No list is complete, so what
// the owner types during a takeover is kept back whatever its field is called.
const secretNames = new RegExp(protectedNames.source + "|\\b(pin|pwd|passwd|pass ?phrase|cc ?(num|number|csc|exp|name|type)|csc|cvc|cvv|ssn|token)\\d*\\b" +
  "|card ?(number|no\\b)|security (code|number)|secret(?!ar)|(recovery|seed) phrase|(api|private|access|auth|secret) ?key|(2fa|authentication|digit) code" +
  "|卡号|安全码|密钥|令牌|校验码|动态码|短信码|身份证", "i");
/** Field names as words: accessToken, cc_number and api-key are how pages write them. */
const spaced = names => names.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/[_.\-\[\]]+/g, " ");

function failure(error) {
  return {error, actionFailed: true};
}

const missingTarget = failure("Target not found on the page as last shown. Read the page as it is now and use its references.");
// Finding this out is the browser doing its job, not failing at it.
const changedTarget = {error: "Nothing was clicked or typed. The page changed since it was read, and this reference no longer stands for what it named. Find the intended record on the page as it is now."};
const handoff = {error: "Owner handoff required"};

const textLimit = 64000;
const unchanged = "Nothing visible changed. The page still reads as it was last returned.";
const unanswered = "Nothing visible changed yet. The page is still waiting for the site to answer. Read it again before repeating anything.";
// How long a report waits for the answer to what an action has sent.
const answerTime = 2000;

function isCrash(error) {
  return /^(?:\w+\.\w+: )?(?:Page|Target) crashed\b/i.test(error?.message);
}

function logFailure(name, error, action = {}) {
  if (typeof name !== "string" || !/^[a-z.]+$/i.test(name)) name = "unknown";
  // Playwright appends DOM snapshots and inputs to the call log. Evaluated
  // page code can also throw arbitrary text on the very first line.
  const headline = text => text.split(/[\r\n?<"]/, 1)[0];
  let message = headline(String(error?.message ?? error)).replace(/(\.evaluate:).*/, "$1 [redacted]");
  for (const input of [action.text, action.key, action.value]) {
    const value = typeof input === "string" && headline(input);
    if (value) message = message.replaceAll(value, "[redacted]");
  }
  console.error(`Browser ${name} failed: ${message.slice(0, 300)}`);
}

function mainNavigation(request) {
  if (!request.isNavigationRequest()) return false;
  // A popup can issue its first request before Playwright has a Frame for it.
  try { return !request.frame().parentFrame(); }
  catch { return true; }
}

async function navigationGate(context, act) {
  // Approval controls where the agent can take the browser. The site chooses
  // its own CDNs and APIs. Its scripts can therefore talk to third parties as
  // in normal browsing, but the broker still blocks private addresses.
  let hosts = new Set();
  let blocked;
  function allowed(url) {
    if (/^https?:$/.test(url.protocol) && hosts.has(url.hostname)) return true;
    blocked = failure(`Navigation to ${url.hostname || url.protocol} blocked. Use browser_open to request approval.`);
    return false;
  }
  await context.route("**/*", (route, request) => {
    if (["media", "font"].includes(request.resourceType())) return route.abort("blockedbyclient");
    const url = new URL(request.url());
    const ok = mainNavigation(request) ? allowed(url) : /^https?:$/.test(url.protocol);
    return ok ? route.continue() : route.abort("blockedbyclient");
  });

  // Playwright routes only the first URL in a redirect chain. Pause each
  // subsequent document request before it leaves Chromium, including popups.
  // A page target's id is its main frame id. Subframes can redirect freely.
  const cdp = await context.browser().newBrowserCDPSession();
  cdp.on("Fetch.requestPaused", async ({requestId, redirectedRequestId, frameId, request}) => {
    try {
      let proceed = true;
      if (redirectedRequestId) {
        const {targetInfos} = await cdp.send("Target.getTargets");
        const main = !frameId || targetInfos.some(t => t.type === "page" && t.targetId === frameId);
        proceed = !main || allowed(new URL(request.url));
      }
      if (proceed) return await cdp.send("Fetch.continueRequest", {requestId});
    } catch (error) {
      // Never let a failed redirect check grant navigation.
      logFailure("Fetch.requestPaused", error);
    }
    try {
      return await cdp.send("Fetch.failRequest", {requestId, errorReason: "BlockedByClient"});
    } catch (error) {
      // A closed target can reject even the terminal command.
      logFailure("Fetch.failRequest", error);
    }
  });
  await cdp.send("Fetch.enable", {patterns: [{resourceType: "Document"}]});

  return async action => {
    hosts = new Set(action.hosts);
    // Also report script-driven navigations that occurred between actions.
    try {
      if (blocked) return blocked;
      const result = await act(action);
      return blocked || result;
    } catch (error) {
      if (blocked) return blocked;
      throw error;
    } finally {
      blocked = undefined;
    }
  };
}

async function openPage(page, url) {
  if (!/^https?:$/.test(new URL(url).protocol)) throw Error("invalid");
  // Some rendered listings return their text well before the last blocking
  // script. Leave time for DOMContentLoaded within the broker's command limit.
  const deadline = {signal: AbortSignal.timeout(20000), timeout: 0};
  await page.goto(url, {waitUntil: "domcontentloaded", ...deadline});
  try {
    // A quiet network can still mean a blank SPA waiting to render.
    const ready = await page.waitForFunction(
      () => !!document.body?.innerText.trim(), null, {polling: 100, ...deadline}
    );
    await ready.dispose();
  } catch (error) {
    if (isCrash(error)) throw error;
    // Rendering is best effort. Even a text-free page may have controls.
  }
}

/**
 * Whether a control lies under a plain part of its own label, as a styled switch
 * does. A click there still reaches it. A link in the label would take the click.
 */
function underItsLabel(target) {
  return target.evaluate(el => {
    el.scrollIntoView({block: "nearest"});
    const { x, y, width, height } = el.getBoundingClientRect();
    const hit = document.elementFromPoint(x + width / 2, y + height / 2), label = el.labels?.[0];
    return hit !== el && Boolean(label?.contains(hit)) && hit.closest("a,button,input,select,textarea,label") === label;
  });
}

/** Every name a page gives each field, and what is in it. To fill in a label is to fill in its field. Runs in the page. */
function fields(elements) {
  return [elements].flat().map(el => {
    el = el.closest("label")?.control || el;
    const names = [el.type, el.name, el.autocomplete, el.id, el.placeholder, el.getAttribute("aria-label"), el.labels?.[0]?.innerText];
    return {names: names.join(" "), value: (el.value ?? el.innerText ?? "").replace(/\s+/g, " ").trim()};
  });
}

/** Waits until a page has left its content alone for `still` ms, or a second at most. */
async function settle(page, still) {
  try {
    await page.evaluate(still => new Promise(resolve => {
      const done = () => { observer.disconnect(); resolve(); };
      let timer = setTimeout(done, still);
      const observer = new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(done, still); });
      observer.observe(document, {subtree: true, childList: true, characterData: true, attributes: true});
      setTimeout(done, 1000);
    }), still);
  } catch (error) {
    if (isCrash(error)) throw error;
    // The action left for another document, or closed this one.
    await page.waitForLoadState("domcontentloaded").catch(() => {});
  }
}

async function launch() {
  const { chromium } = require("playwright-core");
  // Chromium has no network interface other than loopback. Only the host
  // proxy can connect to the outside, including for redirects and resources.
  const relay = net.createServer(socket => {
    const upstream = net.connect(bridge + "/proxy.sock");
    socket.on("error", () => upstream.destroy());
    upstream.on("error", () => socket.destroy());
    socket.pipe(upstream).pipe(socket);
  });
  await new Promise(resolve => relay.listen(8888, "localhost", resolve));
  // The broker stops the previous named container before reusing its profile.
  // Chromium treats its old container hostname as another machine.
  for (const name of ["SingletonLock", "SingletonCookie", "SingletonSocket"]) {
    const file = profile + "/" + name;
    if (fs.lstatSync(file, {throwIfNoEntry: false})?.isSymbolicLink()) fs.unlinkSync(file);
  }
  const context = await chromium.launchPersistentContext(profile, {
    handleSIGTERM: false,
    executablePath: process.env.CHROMIUM || "/usr/bin/chromium",
    viewport, acceptDownloads: false, serviceWorkers: "block",
    proxy: {server: "socks5://localhost:8888", bypass: "<-loopback>"},
    args: ["--disable-dev-shm-usage", "--disable-quic", "--disable-background-networking"]
  });
  context.setDefaultTimeout(5000);
  return context;
}

/**
 * Elements a page made clickable or editable without giving them a role, labels
 * that are the only way to a box drawn by them, and editors, whose content the
 * accessibility tree leaves out. A link without an address only exists to run a
 * script. Runs in the page.
 */
function plainElements() {
  const pointer = el => el && getComputedStyle(el).cursor === "pointer";
  return [...document.body.querySelectorAll(":not(a[href],button,input,select,textarea,option,summary,[role]),[role=textbox]")]
    .filter(el => (el.matches("label") ? el.control && !el.control.checkVisibility()
      : el.matches("a,[onclick],[contenteditable=''],[contenteditable=true]") || pointer(el) && !pointer(el.parentElement)) &&
      el.checkVisibility() && el.getClientRects().length);
}

/**
 * Marks plain elements as controls in the accessibility tree. The tree folds
 * short inline ones into the text around them, so those are put back under
 * their nearest ancestor, which the two sides recognise by its box.
 */
async function addPlain(tree, found) {
  const plain = await found.evaluate(list => list.map(el => {
    const boxes = [];
    for (let at = el; at; at = at.parentElement) {
      const { x, y, width, height } = at.getBoundingClientRect();
      boxes.push([x, y, width, height].map(Math.round).join());
    }
    const box = /^(checkbox|radio)$/.test(el.control?.type) ? {role: el.control.type, name: el.innerText, checked: el.control.checked} : {};
    return {text: el.innerText || el.ariaLabel || el.title || "", boxes, more: {...box, ...(el.isContentEditable && el.role ? {text: el.innerText} : {})}};
  }));
  const places = new Map();
  (function visit(nodes) {
    for (const node of nodes || []) {
      if (!node.box) continue;
      const { x, y, width, height } = node.box;
      const place = [x, y, width, height].map(Math.round).join();
      // An editor and its only paragraph can share a box.
      if (places.get(place)?.role !== "textbox") places.set(place, node);
      // A frame measures its boxes from its own corner.
      if (node.role !== "iframe") visit(node.children);
    }
  })(tree);
  plain.forEach(({text, boxes: [own, ...above], more}, n) => {
    const node = places.get(own);
    if (node) return void Object.assign(node, {cursor: "pointer"}, more);
    const parent = places.get(above.find(box => places.has(box)));
    const siblings = parent ? parent.children ??= [] : tree;
    siblings.push({role: "generic", ref: "#" + n, cursor: "pointer", text, ...more});
  });
}

/** Where the page can be opened again. Left out with parameters, which can hold a login's token. */
function address(url) {
  const { search, hash, href } = new URL(url);
  return search || hash && !/^#!?\/[^?=]*$/.test(hash) ? {} : {address: href};
}

/** Which page an address is, leaving out what a page rewrites while it is being used. */
function place(url) {
  const { origin, pathname, hash } = new URL(url);
  return origin + pathname + (/^#!?\//.test(hash) ? hash : "");
}

/** What a browser's references start with, so that one from before a restart never fits this one. */
const newSeries = () => Array.from({length: 3}, () => "abcdefghijklmnopqrstuvwxyz"[randomInt(26)]).join("");

function browserActions(context, series = newSeries()) {
  let issued = 0;
  // The page as last reported. Targets must still match it.
  let shown;
  // Counts the documents loaded. Within one, a filter may rewrite the address.
  let documents = 0;
  // Search boxes start looking only once the typing has paused for a while.
  let typed = false;
  let current, closingCrashedPage;
  // Set by an action and cleared by a new document. Until then the page may be
  // showing what its own script hopes for rather than what the site has saved.
  let changedInPlace = false;
  // What the last action has sent to the site and is not answered yet.
  const waiting = new Set();
  // What the page asked in a box of the browser's own since the last report.
  let dialog;
  // What the owner typed into this document while in control.
  const ownersWords = new Set();
  function forget() {
    shown = undefined;
  }
  async function close(page) {
    if (!page || page.isClosed()) return;
    try {
      await page.close();
    } catch (error) {
      logFailure("close", error);
    }
  }
  function crash(page) {
    if (page !== current) return;
    current = undefined;
    forget();
    closingCrashedPage = close(page);
  }
  function activate(page) {
    if (page === current || page.isClosed()) return;
    const previous = current;
    current = page;
    forget();
    waiting.clear();
    ownersWords.clear();
    changedInPlace = false;
    page.on("crash", () => crash(page));
    page.on("domcontentloaded", () => {
      if (page !== current) return;
      documents++;
      changedInPlace = false;
      ownersWords.clear();
    });
    page.on("request", request => {
      if (page === current && ["document", "fetch", "xhr"].includes(request.resourceType())) waiting.add(request);
    });
    for (const end of ["requestfinished", "requestfailed"]) page.on(end, request => waiting.delete(request));
    page.on("dialog", async box => {
      try {
        if (box.type() === "beforeunload") return await box.accept();
        dialog = {asks: box.type() !== "alert", words: box.message().slice(0, 300)};
        await box.dismiss();
      } catch (error) {
        // The page can close with its box still open.
        logFailure("dialog", error);
      }
    });
    void close(previous);
  }
  context.on("page", activate);
  for (const page of context.pages()) activate(page);
  async function currentPage() {
    if (closingCrashedPage) await closingCrashedPage;
    if (!current || current.isClosed()) activate(await context.newPage());
    return current;
  }
  async function guarded(page) {
    return await page.locator('input[type=password],input[autocomplete="one-time-code"],iframe[src*="captcha" i], [class*="captcha" i]').count() > 0 ||
      /验证码|人机验证|verify you are human|captcha|verification code/i.test(await page.locator("body").innerText());
  }
  async function look(page) {
    const wall = await guarded(page);
    const tree = await page.ariaSnapshotJSON({mode: "ai", boxes: true});
    const found = await page.evaluateHandle(plainElements);
    await addPlain(tree, found);
    const url = page.url();
    // The tree holds what was typed, including into password fields, but not
    // every name a field goes by.
    const hidden = new Set((await page.locator("input,textarea,[role=textbox]").evaluateAll(fields))
      .filter(({names, value}) => value && secretNames.test(spaced(names))).map(({value}) => value));
    const secret = field => {
      const value = (field.text || "").replace(/\s+/g, " ").trim();
      return wall || secretNames.test(spaced([field.name, field.placeholder].join(" "))) || hidden.has(value) || ownersWords.has(value);
    };
    const controls = new Map(), lines = [], described = outline(tree, {base: url, secret});
    // The same words on another page are another control.
    const same = shown && (shown.url === url || shown.documents === documents && place(shown.url) === place(url));
    if (same) carry(shown.controls, described);
    for (const line of described) {
      let mark = "";
      if (line.handle) {
        line.ref ??= series + ++issued;
        controls.set(line.ref, line);
        mark = `[${line.ref}] `;
      }
      // Only this browser marks what can be used. A page that writes a mark of
      // its own must not pass for one, here or on an approval card.
      lines.push(" ".repeat(line.depth) + mark + [line.text, line.where, line.list].join("").replace(/\[([a-z]+\d+)\]/g, "($1)"));
    }
    /** The element behind a handle, while the page has not been looked at again. */
    const element = async handle => handle.startsWith("#")
      ? (await found.getProperty(handle.slice(1))).asElement() : page.getByRef(handle);
    return {wall, url, documents, controls, lines, element, done: () => found.dispose()};
  }
  /** Waits for the site to answer what an action has sent. A click that looks lost gets repeated. */
  async function answered() {
    const until = Date.now() + answerTime;
    while (waiting.size && Date.now() < until) await new Promise(resolve => setTimeout(resolve, 50));
  }
  async function report(page, whole) {
    if (!whole) {
      await answered();
      await settle(page, typed ? 350 : 100);
    }
    typed = false;
    const now = await look(page), before = shown;
    await now.done();
    const facts = {title: await page.title(), ...(now.wall ? {handoffRequired: true} : {}),
      ...(changedInPlace ? {changedInPlace} : {}), ...(dialog ? {dialog: dialog.words} : {})};
    dialog = undefined;
    const text = now.lines.join("\n");
    if (whole || before?.url !== now.url) Object.assign(facts, address(now.url));
    const difference = whole || before?.url !== now.url ? text : changes(before.lines, now.lines).join("\n");
    shown = now;
    if (difference.length < text.length / 2) return {...facts, changes: difference || (waiting.size ? unanswered : unchanged)};
    // A long result is cut for the model at its end, so the warning goes first.
    return {...facts, ...(text.length > textLimit ? {textTruncated: true} : {}),
      text: text.slice(0, textLimit).replace(/[\uD800-\uDBFF]$/, "")};
  }
  async function read(page, whole) {
    // A popup can close its opener midway through the post-click read.
    // Only repeat the observation, never the action that opened it.
    try {
      const result = await report(page, whole);
      if (!current || current === page) return result;
    } catch (error) {
      if (!current || current === page) throw error;
    }
    return report(current, whole);
  }
  async function screenshot(page) {
    return {...viewport, image:(await page.screenshot()).toString("base64")};
  }
  /**
   * The element a reference stands for right now, or why it must not be touched.
   * The control, its record, its address and its state are all in the reference,
   * so whoever else has looked at the page since makes no difference.
   */
  async function find(page, ref) {
    if (!shown?.controls.has(ref)) return missingTarget;
    for (const hovering of [true, false]) {
      // The pointer the last click left behind can restyle the record under it.
      if (!hovering) await page.mouse.move(0, 0);
      const now = await look(page), target = now.controls.get(ref);
      if (now.wall) return handoff;
      const element = target && await now.element(target.handle);
      await now.done();
      if (element) return element;
    }
    return changedTarget;
  }
  async function operate(page, a) {
    const target = await find(page, a.ref);
    if (target.error) return target;
    if (a.action === "type" && protectedNames.test(spaced((await target.evaluate(fields))[0].names))) return handoff;
    changedInPlace = true;
    waiting.clear();
    typed = a.action === "type";
    if (a.action === "click") await target.click({force: await underItsLabel(target)});
    else if (a.action === "type") await target.fill(a.text);
    else if (a.action === "select") await target.selectOption({label: a.value});
    else throw Error("invalid");
    // Routers and forms often redraw a moment later. The next check must see it.
    await settle(page, 30);
    // Nobody has approved the answer, so it was no.
    if (dialog?.asks) return {error: `The page asked "${dialog.words}" and was answered no. Call hand_over if the owner should answer it.`};
  }
  /** Keeps what the owner has just typed from the agent. */
  async function keepBack(page) {
    const [{value}] = await page.locator(":focus").evaluateAll(fields).then(found => found.length ? found : [{}]);
    if (value) ownersWords.add(value);
  }
  async function act(a) {
    const page = await currentPage();
    if (a.owner) {
      forget();
      if (a.action !== "screenshot") changedInPlace = true;
      if (a.action === "click") await page.mouse.click(a.x, a.y);
      else if (a.action === "type") await page.keyboard.insertText(a.text);
      else if (a.action === "key") await page.keyboard.press(a.key);
      else if (a.action !== "screenshot") throw Error("invalid");
      if (a.action === "type" || a.action === "key") await keepBack(await currentPage());
      return screenshot(await currentPage());
    }
    if (a.action === "read" || a.action === "changes") return read(page, a.action === "read");
    if (a.action === "open") {
      forget();
      await openPage(page, a.url);
      return read(await currentPage(), true);
    }
    if (a.action === "scroll" || a.action === "screenshot") {
      if (await guarded(page)) return handoff;
      if (a.action === "screenshot") return screenshot(page);
      await page.mouse.wheel(0, a.dy);
    } else {
      const refused = await operate(page, a);
      // A list of steps reads the page once, at its end.
      if (refused && (a.step || refused === handoff)) return refused;
      if (a.step) return {};
      return {...refused, ...await read(await currentPage(), false)};
    }
    return read(await currentPage(), false);
  }
  return async a => {
    // A crash may arrive between actions, during one, or only as a Playwright error.
    try {
      if (!closingCrashedPage) {
        const result = await act(a);
        if (!closingCrashedPage) return result;
      }
    } catch (error) {
      if (!closingCrashedPage) {
        if (!isCrash(error)) throw error;
        crash(current);
      }
    }
    await currentPage();
    closingCrashedPage = undefined;
    return failure("Page crashed and was reset. Open the URL again.");
  };
}

/** What the agent may know about an action that threw. */
function explain(action, error) {
  logFailure(action.action, error, action);
  if (action.action === "click" && /^(?:locator\.click: )?Timeout\b/.test(error?.message)) {
    return failure("Click timed out. The target may be covered by a dialog or not clickable. Read the page and close any dialog first.");
  }
  return failure("Browser action failed. Read the page before continuing.");
}

// The caller gives up after 30 s, and one bad step can take 6 of them.
const stepsTime = 15000;

/**
 * Adds an ordered list of actions as one. Every step passes the same checks as
 * on its own, against the page as it was read before the list. The first that
 * does not go through ends the list, because later ones may build on it.
 */
function withSteps(execute, now = Date.now) {
  return async a => {
    if (a.action !== "steps") return execute(a);
    const until = now() + stepsTime;
    let done = 0, stopped;
    for (const step of a.steps) {
      if (now() > until) {
        stopped = failure("Out of time. Send the remaining steps in another call.");
        break;
      }
      const result = await execute({...step, hosts: a.hosts, step: true}).catch(error => explain(step, error));
      if (result.error) {
        // Only these are known to have touched nothing.
        const untouched = [missingTarget, changedTarget, handoff].includes(result);
        stopped = untouched ? result : {...result,
          error: `Step ${done + 1} may have taken effect. Check before repeating it. ${result.error}`};
        break;
      }
      done++;
    }
    // Steps already taken must be reported even if the page cannot be read.
    const {error, actionFailed, ...page} = await execute({action: "changes", hosts: a.hosts})
      .catch(error => explain({action: "read"}, error));
    const problem = stopped || (error ? {error, actionFailed} : undefined);
    return {done, of: a.steps.length,
      ...(problem ? {error: problem.error, ...(done ? {} : {actionFailed: problem.actionFailed})} : {}), ...page};
  };
}

async function reply(execute, text) {
  let action;
  try {
    action = JSON.parse(text);
    const result = await execute(action);
    if (result.error) logFailure(action.action, result.error, action);
    // Half an emoji, which a page can hold, cannot be sent to a model.
    return JSON.stringify(result, (_, value) => typeof value === "string" ? value.toWellFormed() : value) + "\n";
  } catch (error) {
    // JSON parse errors can quote the original request.
    if (!action?.action) console.error("Invalid browser request");
    return JSON.stringify(explain(action || {}, error)) + "\n";
  }
}

async function start() {
  const context = await launch();
  const execute = withSteps(await navigationGate(context, browserActions(context)));
  let pending = Promise.resolve();
  const server = net.createServer(socket => {
    socket.on("error", () => {});
    socket.setEncoding("utf8");
    let text = "";
    socket.on("data", chunk => {
      text += chunk;
      if (text.length > 131072) return socket.destroy();
      if (!text.includes("\n")) return;
      socket.removeAllListeners("data");
      pending = pending.then(async () => {
        socket.end(await reply(execute, text));
      }).catch(error => {
        // A failed reply must not reject the queue for every later socket.
        logFailure("socket", error);
        socket.destroy();
      });
    });
  });
  const path = bridge+"/browser.sock";
  fs.rmSync(path,{force:true});
  server.listen(path);
  process.on("SIGTERM",async()=>{await context.close();process.exit(0)});
}

module.exports = { browserActions, navigationGate, openPage, reply, withSteps };
if (require.main === module) start().catch(()=>process.exit(1));
