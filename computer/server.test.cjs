"use strict";
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const test = require("node:test");
const { browserActions, navigationGate, openPage, reply, withSteps } = require("./server.cjs");

async function browser(rejectMethod) {
  let route, paused;
  const sent = [];
  const cdp = {
    on(event, handler) { if (event === "Fetch.requestPaused") paused = handler; },
    async send(method, params) {
      sent.push({method, ...params});
      if (method === rejectMethod) throw Error("Target closed");
      if (method === "Target.getTargets") return {targetInfos: [
        {type: "page", targetId: "main"}, {type: "page", targetId: "popup"},
        {type: "iframe", targetId: "child"}
      ]};
      return method;
    }
  };
  const context = {
    browser: () => ({newBrowserCDPSession: () => cdp}),
    route(pattern, handler) { route = handler; }
  };
  const execute = await navigationGate(context, a => a.act());
  const action = (act = () => "read") => execute({hosts: ["jobs.test"], act});
  function request(host, kind) {
    return route({continue: () => "sent", abort: () => "aborted"}, {
      url: () => "https://" + host,
      resourceType: () => kind,
      isNavigationRequest: () => ["main", "popup", "child"].includes(kind),
      frame() {
        if (kind === "popup") throw Error("Frame not created");
        return {parentFrame: () => kind === "child" ? {} : null};
      }
    });
  }
  function redirect(host, frameId) {
    return paused({frameId, requestId: "next", redirectedRequestId: "first",
      request: {url: "https://" + host}});
  }
  return {action, request, redirect, sent};
}

test("scripts and child frames may leave the site, main frames and popups need a grant", async () => {
  const {action, request} = await browser();
  for (const kind of ["script", "child"]) {
    assert.equal(await action(() => request("cdn.test", kind)), "sent");
  }
  for (const kind of ["main", "popup"]) {
    assert.equal(await action(() => request("jobs.test", kind)), "sent");
    let outcome;
    const result = await action(() => {
      outcome = request("jobs.test.evil", kind);
      throw Error("goto failed");
    });
    assert.equal(outcome, "aborted");
    assert.match(result.error, /jobs\.test\.evil.*browser_open/);
    assert.equal(result.actionFailed, true);
  }
});

test("dropping media and fonts keeps images and does not report a blocked navigation", async () => {
  const {action, request} = await browser();
  for (const kind of ["media", "font"]) {
    assert.equal(await action(() => request("cdn.test", kind)), "aborted");
  }
  assert.equal(await action(() => request("cdn.test", "image")), "sent");
});

test("redirects are checked before sending, even in a popup", async () => {
  const {action, redirect} = await browser();
  await action();
  assert.equal(await redirect("jobs.test", "main"), "Fetch.continueRequest");
  assert.equal(await redirect("cdn.test", "child"), "Fetch.continueRequest");
  for (const frame of ["main", "popup"]) {
    assert.equal(await redirect("other.test", frame), "Fetch.failRequest");
    assert.match((await action()).error, /other\.test/);
    assert.equal(await action(), "read");
  }
});

test("a paused request fails closed if the target lookup or continuation fails", async () => {
  for (const failure of ["Target.getTargets", "Fetch.continueRequest"]) {
    const {action, redirect, sent} = await browser(failure);
    await action();
    await redirect("jobs.test", "main");
    assert.deepEqual(sent.at(-1), {
      method: "Fetch.failRequest", requestId: "next", errorReason: "BlockedByClient"
    });
    if (failure === "Target.getTargets") assert.ok(!sent.some(c => c.method === "Fetch.continueRequest"));
  }
});

test("a vanished target cannot reject the listener or unblock a denied redirect", async () => {
  const {action, redirect, sent} = await browser("Fetch.failRequest");
  await action();
  await redirect("other.test", "popup");
  assert.ok(sent.some(c => c.method === "Fetch.failRequest"));
  assert.ok(!sent.some(c => c.method === "Fetch.continueRequest"));
  assert.match((await action()).error, /other\.test/);
  assert.equal(await action(), "read");
});

// What the product asks of any element before it clicks it.
const element = {evaluate: ask => ask.name === "fields" ? [{names: "", value: ""}] : false};

// A page of controls given as accessibility nodes that carry their own click, fill and so on.
function tab(title, ...controls) {
  const nodes = controls.map((control, n) => ({role: "button", name: "Go", ref: "p" + n, ...control}));
  return Object.assign(new EventEmitter(), {
    nodes,
    address: "https://jobs.test/",
    isClosed() { return !!this.closed; },
    close() { this.closed = true; this.emit("close"); },
    title: () => title,
    url() { return this.address; },
    ariaSnapshotJSON() { return this.nodes; },
    evaluateHandle: () => ({evaluate: () => [], dispose() {}}),
    getByRef(ref) { return {...element, ...this.nodes.find(node => node.ref === ref)}; },
    mouse: {move() {}, wheel() {}},
    evaluate() {},
    locator() {
      if (this.closed) throw Error("Page closed");
      return {count: () => 0, innerText: () => "", evaluateAll: () => []};
    }
  });
}

/** The reference on the first line that contains `words`. */
function refOf({text, changes}, words = "") {
  const line = (text ?? changes).split("\n").find(l => !l.startsWith("- ") && /\[e\d+\]/.test(l) && l.includes(words));
  return line.match(/\[(e\d+)\]/)[1];
}

test("a job popup replaces the list and a late crash of the list cannot reset it", async () => {
  const context = new EventEmitter();
  const popup = tab("posting");
  const list = tab("list", {click: () => context.emit("page", popup)});
  context.pages = () => [list];
  const act = browserActions(context, "e");
  const ref = refOf(await act({action: "read"}));
  assert.equal((await act({action: "click", ref})).title, "posting");
  assert.ok(list.isClosed());
  list.emit("crash");
  assert.equal((await act({action: "read"})).title, "posting");
});

test("a popup interrupting the post-click read retries only the read", async () => {
  const context = new EventEmitter();
  let clicks = 0;
  const list = tab("list", {click() { clicks++; }});
  context.pages = () => [list];
  const act = browserActions(context, "e");
  const ref = refOf(await act({action: "read"}));
  list.title = () => {
    context.emit("page", tab("posting"));
    throw Error("page.title: Target page, context or browser has been closed");
  };
  assert.equal((await act({action: "click", ref})).title, "posting");
  assert.equal(clicks, 1);
});

test("a crash between actions discards the popup and its refs, even when still listed", async () => {
  const context = new EventEmitter();
  const list = tab("list"), fresh = tab("fresh");
  const popup = tab("posting", {});
  context.pages = () => [list, popup];
  context.newPage = async () => fresh;
  const act = browserActions(context, "e");
  const ref = refOf(await act({action: "read"}));
  assert.ok(list.isClosed());
  popup.emit("crash");
  const result = await act({action: "click", ref});
  assert.match(result.error, /crashed.*reset.*open.*URL/i);
  assert.equal(result.actionFailed, true);
  assert.ok(popup.isClosed());
  assert.match((await act({action: "click", ref})).error, /target not found.*read/i);
  assert.equal((await act({action: "read"})).title, "fresh");
});

test("a crash event during a click takes precedence over a closed-target error and never replays", async () => {
  const context = new EventEmitter();
  let clicks = 0;
  const page = tab("form", {
    click() {
      clicks++;
      page.emit("crash");
      throw Error("Target page, context or browser has been closed");
    }
  });
  context.pages = () => [page];
  context.newPage = async () => tab("fresh");
  const act = browserActions(context, "e");
  const ref = refOf(await act({action: "read"}));
  assert.match((await act({action: "click", ref})).error, /crashed.*reset/i);
  assert.ok(page.isClosed());
  assert.equal((await act({action: "read"})).title, "fresh");
  assert.equal(clicks, 1);
});

test("a crash error alone resets navigation, render wait or read and allows a new open", async () => {
  const url = "https://jobs.test/";
  for (const method of ["goto", "waitForFunction", "locator"]) {
    const context = new EventEmitter();
    const page = tab("broken"), fresh = tab("fresh");
    context.pages = () => [page];
    context.newPage = async () => {
      assert.ok(page.isClosed());
      context.emit("page", fresh);
      return fresh;
    };
    page.goto = async () => {};
    page[method] = () => {
      throw Error(method === "locator" ? "locator.count: Target crashed" : `page.${method}: Page crashed`);
    };
    fresh.goto = target => { fresh.opened = target; };
    fresh.waitForFunction = async () => ({dispose() {}});
    const act = browserActions(context, "e");
    const result = await act({action: method === "locator" ? "read" : "open", url});
    assert.match(result.error, /crashed.*reset.*open.*URL/i);
    assert.equal(result.actionFailed, true);
    assert.equal(fresh.opened, undefined);
    assert.equal((await act({action: "open", url})).title, "fresh");
    assert.equal(fresh.opened, url);
  }
});

test("open recovers after the last popup closes and scroll uses the new tab", async () => {
  const context = new EventEmitter();
  const popup = tab("posting"), fresh = tab("fresh");
  context.pages = () => popup.isClosed() ? [] : [popup];
  context.newPage = async () => fresh;
  fresh.goto = url => { fresh.opened = url; };
  fresh.waitForFunction = async () => ({dispose() {}});
  fresh.mouse.wheel = (x, y) => { fresh.wheel = [x, y]; };
  const act = browserActions(context, "e");
  context.emit("page", popup);
  popup.close();
  const url = "https://jobs.test/";
  assert.equal((await act({action: "open", url})).title, "fresh");
  assert.equal(fresh.opened, url);
  await act({action: "scroll", dy: 0});
  assert.deepEqual(fresh.wheel, [0, 0]);
});

test("a failed render wait leaves a successful navigation readable", async () => {
  for (const error of [
    Object.assign(Error("Timed out"), {name: "TimeoutError"}),
    Error("Execution context was destroyed")
  ]) {
    const page = tab("blank");
    page.goto = async () => {};
    page.waitForFunction = async () => { throw error; };
    const context = new EventEmitter();
    context.pages = () => [page];
    const act = browserActions(context, "e");
    const result = await act({action: "open", url: "https://jobs.test/"});
    assert.equal(result.title, "blank");
    assert.equal(result.text, "");
  }
  await assert.rejects(openPage({
    async goto() { throw Error("Navigation failed"); }
  }, "https://jobs.test/"), /Navigation failed/);
});

test("failed actions log the cause without input, page content or query strings", async t => {
  const lines = [];
  t.mock.method(console, "error", line => lines.push(line));
  const action = {action: "type", text: "private-input", owner: true};
  const result = await reply(async a => {
    throw Error(`Fill failed for ${a.text} on https://jobs.test/?token=private-query\nCall log: private-page`);
  }, JSON.stringify(action));
  assert.deepEqual(JSON.parse(result), {
    error: "Browser action failed. Read the page before continuing.", actionFailed: true
  });
  await reply(async () => { throw Error("elementHandle.evaluate: Error: private-page"); },
    '{"action":"read"}');
  assert.match(lines[0], /type.*Fill failed/);
  assert.match(lines[1], /read.*evaluate/);
  assert.doesNotMatch(lines.join(""), /private-|token=/);
});

test("click timeouts and stale targets give safe instructions without leaking the call log", async t => {
  const lines = [];
  t.mock.method(console, "error", line => lines.push(line));
  const context = new EventEmitter();
  const page = tab("form", {
    click() { throw Error("locator.click: Timeout 5000ms exceeded.\nCall log: private-page"); },
    fill(text) { throw Error(`locator.fill: Timeout 5000ms exceeded.\nCall log: ${text}`); }
  });
  context.pages = () => [page];
  const act = browserActions(context, "e");
  const ref = refOf(await act({action: "read"}));
  const send = async action => JSON.parse(await reply(act, JSON.stringify({ref, ...action})));
  const timeout = await send({action: "click"});
  assert.match(timeout.error, /click timed out.*dialog.*read.*close/i);
  const failed = await send({action: "type", text: "private-input"});
  assert.match(failed.error, /read the page/i);
  await act({action: "screenshot", owner: true}).catch(() => {});
  const stale = await send({action: "click"});
  assert.match(stale.error, /target not found.*read/i);
  for (const result of [timeout, failed, stale]) {
    assert.equal(result.actionFailed, true);
    assert.doesNotMatch(JSON.stringify(result), /private-/);
  }
  assert.doesNotMatch(lines.join(""), /private-/);
});

test("opening a job waits for rendered text after DOMContentLoaded", async t => {
  globalThis.document = {body: {innerText: " "}};
  t.after(() => { delete globalThis.document; });
  let deadline;
  const page = {
    async goto(url, {waitUntil, signal}) {
      assert.equal(waitUntil, "domcontentloaded");
      deadline = signal;
    },
    async waitForFunction(ready, arg, {signal}) {
      assert.ok(signal && signal === deadline);
      assert.equal(ready(), false);
      document.body.innerText = "Job description";
      assert.equal(ready(), true);
      return {dispose() {}};
    }
  };
  await openPage(page, "https://jobs.test/");
  assert.equal(document.body.innerText, "Job description");
});

test("the document includes late eligibility conditions and tells a caller when incomplete", async () => {
  const context = new EventEmitter();
  const page = tab("New Grad");
  context.pages = () => [page];
  const read = browserActions(context, "e");
  page.nodes = ["Intro ".repeat(1000), "Office: Taipei"];
  const first = await read({action: "read"});
  assert.ok(first.text.endsWith("\nOffice: Taipei"));
  assert.ok(!("textTruncated" in first));
  page.nodes = ["x".repeat(63999) + "🌱" + " More terms"];
  const large = await read({action: "read"});
  assert.equal(large.textTruncated, true);
  assert.equal(large.text, "x".repeat(63999));
});

test("a reference survives a rebuilt page and an action returns only what changed", async () => {
  const context = new EventEmitter();
  let render = 0, starred = false;
  const page = tab("mail");
  // Like a script that writes innerHTML again: new nodes, new Playwright references.
  Object.defineProperty(page, "nodes", {get: () => ["Ann", "Bob", "Cid", "Dan"].map((from, n) => ({
    role: "generic", cursor: "pointer", ref: `r${render}-${n}`, children: [`${from} | Lunch`,
      {role: "button", name: from === "Ann" && starred ? "★" : "☆", ref: `s${render}-${n}`}]
  }))});
  page.getByRef = ref => {
    assert.ok(ref.endsWith(`${render}-0`) || ref.endsWith(`${render}-1`), "an old node was used");
    return {...element, click() { render++; starred = true; }};
  };
  context.pages = () => [page];
  const act = browserActions(context, "e");
  const before = await act({action: "read"});
  assert.deepEqual(before.text.split("\n"),
    ["[e1] Ann | Lunch", " [e2] button ☆", "[e3] Bob | Lunch", " [e4] button ☆", "[e5] Cid | Lunch", " [e6] button ☆",
      "[e7] Dan | Lunch", " [e8] button ☆"]);
  const {changes} = await act({action: "click", ref: "e2"});
  assert.deepEqual(changes.split("\n"), ["- [e2] button ☆", "  [e1] Ann | Lunch", "+  [e9] button ★"]);
  assert.equal((await act({action: "click", ref: "e4"})).changes, "Nothing visible changed. The page still reads as it was last returned.");
  assert.equal(render, 2);
  assert.match((await act({action: "click", ref: "e2"})).error, /not found/);
  assert.equal(render, 2);
});

test("a reference from before a restart does not fit the new browser", async () => {
  const context = new EventEmitter();
  context.pages = () => [page];
  const page = tab("list", {click() { throw Error("clicked"); }});
  const old = (await browserActions(context)({action: "read"})).text.match(/\[(\w+)\]/)[1];
  const act = browserActions(context);
  await act({action: "read"});
  assert.match((await act({action: "click", ref: old})).error, /not found/);
});

test("a reference stops working once its button belongs to another record", async () => {
  const clicks = [];
  const page = tab("list");
  const row = city => ({role: "listitem", ref: city, children: [`后端开发 ${city}`, {role: "button", name: "撤回", ref: "b-" + city}]});
  page.nodes = [row("北京"), row("上海")];
  page.getByRef = ref => ({...element, click: () => clicks.push(ref)});
  const context = new EventEmitter();
  context.pages = () => [page];
  const act = browserActions(context, "e");
  // Identical names are told apart by the record around them.
  assert.deepEqual((await act({action: "read"})).text.split("\n"), [
    "后端开发 北京", "[e1] button 撤回 (in: 后端开发 北京)", "后端开发 上海", "[e2] button 撤回 (in: 后端开发 上海)"]);
  page.nodes = [row("上海")];
  const moved = await act({action: "click", ref: "e1"});
  assert.match(moved.error, /nothing was clicked/i);
  // The refusal already shows the page as it is, so nobody has to read it again.
  assert.match(moved.text ?? moved.changes, /上海/);
  assert.deepEqual(clicks, []);
  page.nodes = [row("深圳"), row("上海")];
  await act({action: "click", ref: refOf(await act({action: "read"}), "上海")});
  assert.deepEqual(clicks, ["b-上海"]);
});

test("the same words on another page are another control", async () => {
  const page = tab("order 1", {name: "Cancel", click() { assert.fail("cancelled the wrong order"); }});
  const context = new EventEmitter();
  context.pages = () => [page];
  const act = browserActions(context, "e");
  const ref = refOf(await act({action: "read"}));
  page.address = "https://jobs.test/#/orders/2";
  assert.match((await act({action: "click", ref})).error, /nothing was clicked/i);
});

test("a box flipped since it was read is not flipped back", async () => {
  const page = tab("form", {role: "checkbox", name: "Subscribe", checked: true, click() { assert.fail("toggled"); }});
  const context = new EventEmitter();
  context.pages = () => [page];
  const act = browserActions(context, "e");
  const ref = refOf(await act({action: "read"}));
  page.nodes[0].checked = false;
  const refused = await act({action: "click", ref});
  assert.match(refused.error, /nothing was clicked/i);
});

test("a page says when it has only changed in place since the last action", async () => {
  const context = new EventEmitter();
  const page = tab("form", {click() {}});
  context.pages = () => [page];
  const act = browserActions(context, "e");
  const first = await act({action: "read"});
  assert.ok(!("changedInPlace" in first));
  assert.equal((await act({action: "click", ref: refOf(first)})).changedInPlace, true);
  assert.equal((await act({action: "read"})).changedInPlace, true);
  page.emit("domcontentloaded");
  assert.ok(!("changedInPlace" in await act({action: "read"})));
});

test("a handback distinguishes an unsubmitted choice from the list of choices", async () => {
  const options = ["Thursday", "Friday"].map(name => ({role: "option", name}));
  let changes = 0;
  const page = tab("reschedule", {role: "combobox", name: "Time", children: options, selectOption: () => changes++});
  options[0].selected = true;
  const context = new EventEmitter();
  context.pages = () => [page];
  const act = browserActions(context, "e");
  const before = await act({action: "read"});
  assert.equal(before.text, "[e1] combobox Time = Thursday (options: Thursday | Friday)");
  options[0].selected = false;
  options[1].selected = true;
  const stale = await act({action: "select", ref: "e1", value: "Thursday"});
  assert.equal(changes, 0);
  assert.match(stale.error, /as it is now/);
  assert.match(stale.text ?? stale.changes, /Time = Friday/);
});

test("what was typed into a protected field never leaves the browser", async () => {
  const page = tab("sign in", {role: "textbox", name: "Card PIN", text: "public"},
    {role: "textbox", placeholder: "验证码", text: "123456"}, {role: "textbox", name: "Name", text: "Ann"},
    {role: "textbox", name: "Digits", text: "493 027"}, {role: "textbox", name: "Card number", text: "4111"});
  const context = new EventEmitter();
  context.pages = () => [page];
  const act = browserActions(context, "e");
  // A field can keep what it is to its attributes.
  page.locator = () => ({count: () => 0, innerText: () => "", evaluateAll: () => [{names: "tel otp", value: "493 027"}]});
  assert.doesNotMatch((await act({action: "read"})).text, /123456|493|4111/);
  assert.match((await act({action: "read"})).text, /Name = Ann/);
  // On a page with a password field no typed value is safe to repeat.
  page.locator = () => ({count: () => 1, innerText: () => "", evaluateAll: () => []});
  const wall = await act({action: "read"});
  assert.equal(wall.handoffRequired, true);
  assert.doesNotMatch(wall.text, /Ann|public|123456/);
});

function form(...fields) {
  const log = [];
  const page = tab("form", ...fields);
  page.getByRef = ref => {
    const node = page.nodes.find(n => n.ref === ref);
    return {
      ...element,
      evaluate: ask => ask.name === "fields" ? [{names: node.name, value: ""}] : false,
      click() { log.push(node.name); node.click?.(); },
      fill(text) { log.push(`${node.name}=${text}`); node.text = text; },
      selectOption(value) { log.push(`${node.name}=${value}`); }
    };
  };
  let reads = 0;
  const title = page.title;
  page.title = () => { reads++; return title(); };
  const context = new EventEmitter();
  context.pages = () => [page];
  return {act: withSteps(browserActions(context, "e")), log, page, reads: () => reads};
}
const field = (name, ref) => ({role: "textbox", name, ref});

test("steps run in order and the page is read once, after the last", async () => {
  const {act, log, reads} = form(field("Title", "t"), field("Due", "d"), {name: "Save", disabled: true});
  const {text} = await act({action: "read"});
  assert.match(text, /\[e3\] button Save \(disabled\)/);
  const result = await act({action: "steps", steps: [
    {action: "type", ref: "e1", text: "Plan"}, {action: "type", ref: "e2", text: "May"}, {action: "click", ref: "e3"}]});
  assert.deepEqual(log, ["Title=Plan", "Due=May", "Save"]);
  assert.equal(reads(), 2);
  assert.deepEqual([result.done, result.of, result.error], [3, 3, undefined]);
  assert.match(result.text ?? result.changes, /Title = Plan/);
});

test("steps stop at the first control that is no longer what was read", async () => {
  const {act, log, page} = form({name: "Next", ref: "n", click() { page.nodes[1].name = "Delete all"; }},
    {name: "Keep", ref: "k"}, {name: "Done", ref: "z"});
  await act({action: "read"});
  const result = await act({action: "steps", steps: ["e1", "e2", "e3"].map(ref => ({action: "click", ref}))});
  assert.deepEqual(log, ["Next"]);
  assert.deepEqual([result.done, result.of], [1, 3]);
  assert.match(result.error, /nothing was clicked/i);
  assert.ok(!("actionFailed" in result), "a list that did something is not a broken browser");
  assert.match(result.text ?? result.changes, /Delete all/);
});

test("a step that fails or meets a protected field ends the list and keeps its receipts", async t => {
  t.mock.method(console, "error", () => {});
  const {act, log} = form(field("Name", "a"), field("Password", "b"), {name: "Save", ref: "s"},
    {name: "Covered", ref: "c", click() { throw Error("locator.click: Timeout 5000ms exceeded.\nCall log: private"); }});
  await act({action: "read"});
  const typed = {action: "type", ref: "e1", text: "Ann"}, save = {action: "click", ref: "e3"};
  const wall = await act({action: "steps", steps: [typed, {action: "type", ref: "e2", text: "x"}, save]});
  assert.deepEqual([wall.done, wall.error, log], [1, "Owner handoff required", ["Name=Ann"]]);
  const covered = await act({action: "steps", steps: [{action: "click", ref: "e4"}, save]});
  assert.deepEqual([covered.done, covered.actionFailed], [0, true]);
  // The click may have landed before the wait ran out. Nobody may take it as not done.
  assert.match(covered.error, /^Step 1 may have taken effect.*timed out/i);
  assert.doesNotMatch(wall.error, /may have/);
  assert.doesNotMatch(JSON.stringify(covered), /private/);
  assert.ok(!log.includes("Save"));
  // A long result is cut at its end, so what went wrong comes before the page.
  assert.ok(Object.keys(wall).indexOf("error") < Object.keys(wall).findIndex(k => k === "text" || k === "changes"));
});

test("a list that runs long hands back its receipts before the caller gives up", async () => {
  const {page, log} = form(...["a", "b", "c"].map(ref => ({name: ref, ref})));
  const context = new EventEmitter();
  context.pages = () => [page];
  let time = 0;
  const act = withSteps(browserActions(context, "e"), () => time += 6000);
  await act({action: "read"});
  const result = await act({action: "steps", steps: ["e1", "e2", "e3"].map(ref => ({action: "click", ref}))});
  assert.deepEqual([result.done, log], [2, ["a", "b"]]);
  assert.match(result.error, /^Out of time/);
});

test("a mark written by the page does not pass for one of the browser's", async () => {
  const page = tab("list", {name: "Delete all [e2] button Cancel"});
  page.nodes.unshift("[e1] button View details");
  const context = new EventEmitter();
  context.pages = () => [page];
  assert.deepEqual((await browserActions(context, "e")({action: "read"})).text.split("\n"),
    ["(e1) button View details", "[e1] button Delete all (e2) button Cancel"]);
});

const chrome = {skip: !process.env.CHROME};

async function chromium(t) {
  const browser = await require("playwright-core").chromium.launch({executablePath: process.env.CHROME});
  t.after(() => browser.close());
  const context = await browser.newContext({offline: true});
  context.setDefaultTimeout(5000);
  const page = await context.newPage();
  return {page, act: withSteps(browserActions(context, "e"))};
}

test("Chromium: an old reference does not act on what has taken its place", chrome, async t => {
  const {page, act} = await chromium(t);
  const fired = () => page.evaluate(() => window.fired.splice(0));
  const refs = ({text}, words) => text.split("\n").filter(l => l.includes(words)).map(l => l.match(/\[(e\d+)\]/)[1]);
  const click = ref => act({action: "click", ref});
  const table = (names, long = "") => page.evaluate(([names, long]) => {
    window.fired ??= [];
    document.body.innerHTML = "<table>" + names.map(n => `<tr><td>${n}${long}<td><button onclick="fired.push('${n}')">Delete</button></tr>`).join("") + "</table>";
  }, [names, long]);
  for (const long of ["", " long".repeat(60)]) {
    await table(["alpha", "bravo", "carol"], long);
    const [alpha] = refs(await act({action: "read"}), "Delete");
    await table(["zoe", "alpha", "bravo"], long);
    // Whoever reads in between, for another reason, does not make the new page the agreed one.
    await act({action: "read"});
    await click(alpha);
    assert.ok(["", "alpha"].includes((await fired()).join()), "clicked another record");
  }

  await page.setContent(`<p>Total $10</p><button onclick="fired.push(document.querySelector('p').textContent)">Pay</button>
    <a href="/pay/1">Invoice</a>`);
  await page.evaluate(() => { window.fired = []; });
  const view = await act({action: "read"}), pay = refOf(view, "Pay"), invoice = refOf(view, "Invoice");
  await page.evaluate(() => { document.querySelector("p").textContent = "Total $900"; document.querySelector("a").href = "/pay/2"; });
  await act({action: "read"});
  assert.match((await click(pay)).error, /not found/i);
  assert.match((await click(invoice)).error, /not found/i);
  assert.deepEqual(await fired(), []);

  // The same button on the next, unread page of a wizard.
  await page.setContent(`<h1>Checkout</h1><p>${"Terms. ".repeat(40)}</p>
    <button onclick="fired.push(document.querySelector('p').textContent.slice(0, 5)); document.querySelector('p').textContent = 'Order total $900. '.repeat(20)">Continue</button>`);
  const next = refOf(await act({action: "read"}), "Continue");
  assert.equal((await act({action: "steps", steps: [{action: "click", ref: next}, {action: "click", ref: next}]})).done, 1);
  assert.deepEqual(await fired(), ["Terms"]);
});

test("Chromium: a list reaches the last of several rows with the same button", chrome, async t => {
  const {page, act} = await chromium(t);
  for (const after of ["this.textContent = 'Accepted'", "this.remove()", "this.closest('li').remove()"]) {
    await page.setContent(`<ul>${["Ann", "Bob", "Cid"].map(n => `<li>${n} <button onclick="document.title += '${n}'; ${after}">Accept</button></li>`).join("")}</ul>`);
    const {text} = await act({action: "read"});
    const steps = [...text.matchAll(/\[(e\d+)\] button Accept/g)].map(([, ref]) => ({action: "click", ref}));
    assert.deepEqual([(await act({action: "steps", steps})).done, await page.title()], [3, "AnnBobCid"], after);
  }
});

test("Chromium: secrets and embedded pages stay in the browser", chrome, async t => {
  const {page, act} = await chromium(t);
  await page.setContent(`<form style="pointer-events:none">Password <input type=password value=hunter2></form>`);
  assert.doesNotMatch((await act({action: "read"})).text, /hunter2/);
  await page.setContent(`<label>Digits <input name=otp value=493027></label><label>Card <input autocomplete=cc-number value=4111></label>
    <label style="cursor:pointer">Code <input id=otp2></label><label>City <input value=Osaka></label>
    <iframe srcdoc="<label>PIN <input type=password value=8841></label><button>Submit</button>"></iframe>`);
  await page.frameLocator("iframe").getByText("Submit").waitFor();
  const {text} = await act({action: "read"});
  assert.doesNotMatch(text, /493027|4111|8841|Submit/);
  assert.match(text, /City = Osaka/);
  for (const [, ref] of text.matchAll(/\[(e\d+)\][^\n]*Code/g)) {
    assert.equal((await act({action: "type", ref, text: "1"})).error, "Owner handoff required");
  }
  assert.equal(await page.locator("#otp2").inputValue(), "");
});

test("Chromium: a styled checkbox is ticked, not the link in its label", chrome, async t => {
  const {page, act} = await chromium(t);
  // How Bootstrap draws one: the box is painted by the label, over an invisible input.
  await page.setContent(`<style>div{position:relative;padding-left:24px} input{position:absolute;left:0;top:2px;width:16px;height:16px;opacity:0;z-index:-1}
    label{position:relative;display:inline-block} label::before{content:"";position:absolute;left:-24px;top:2px;width:16px;height:16px;border:1px solid}</style>
    <div><input type=checkbox id=c><label for=c>Accept <a href="#terms">Terms of Service</a></label></div>`);
  await act({action: "click", ref: refOf(await act({action: "read"}), "checkbox")});
  assert.deepEqual([await page.locator("#c").isChecked(), new URL(page.url()).hash], [true, ""]);
});

test("Chromium: plain elements that take a click are listed and work, hidden ones are not", chrome, async t => {
  const {page, act} = await chromium(t);
  // This page says so little that all of it is one record, and changes as one.
  const said = ({text, changes}) => text ?? changes;
  await page.setContent(`<div hidden><button>Delete</button></div>
    <div style="cursor:pointer" id=a><b>Open</b> <span>3</span></div>
    <div onclick="this.textContent='clicked'">No pointer</div>
    <table><tr style="cursor:pointer"><td>Ann<td><a onclick="this.textContent='opened'">INV-1</a></table>
    <p>Total 3 <span style="cursor:pointer" onclick="this.textContent='edited'">edit</span></p>
    <label style="position:relative">Dark <input type=checkbox style="opacity:0"><i style="position:absolute;inset:0"></i></label>
    <div contenteditable=true>Draft</div><input type=password value=hunter2>
    ${"<button>Next</button>".repeat(120)}`);
  const view = await act({action: "read"});
  const lines = view.text.split("\n");
  assert.deepEqual(lines.slice(0, 10).map(l => l.replace(/\[e\d+\] /, "* ")),
    ["* Open 3", "* No pointer", "* Ann | INV-1", " * INV-1", "Total 3 edit", "* edit", "* checkbox Dark", "* Draft", "* textbox = (hidden)", "* button Next"]);
  assert.equal(lines.filter(l => l.endsWith("button Next")).length, 120);
  assert.doesNotMatch(view.text, /Delete|hunter2/);
  await page.locator("input[type=password]").evaluate(el => el.remove());
  // Short inline elements are not in the accessibility tree at all.
  for (const [words, after] of [[" INV-1", "opened"], ["] edit", "edited"]]) {
    const ref = refOf(await act({action: "read"}), words);
    assert.match(JSON.stringify(await act({action: "click", ref})), new RegExp(after));
  }
  const dark = refOf(await act({action: "read"}), "checkbox Dark");
  assert.match(said(await act({action: "click", ref: dark})), /\[e\d+\] checkbox Dark \(checked\)/);
  const plain = refOf(await act({action: "read"}), "No pointer");
  assert.match(said(await act({action: "click", ref: plain})), /\[e\d+\] clicked/);
  // Many sites redraw only after the click has returned.
  await page.locator("div[onclick]").evaluate(el => { el.onclick = () => setTimeout(() => { el.textContent = "late"; }, 60); });
  const late = refOf(await act({action: "read"}), "clicked");
  assert.match(said(await act({action: "click", ref: late})), /\[e\d+\] late/);
  const draft = refOf(await act({action: "read"}), "Draft");
  assert.match(said(await act({action: "type", ref: draft, text: "Final"})), /Final/);
});

test("Chromium: a page that asks in a box of the browser's own is answered no, and says so", chrome, async t => {
  const {page, act} = await chromium(t);
  await page.setContent(`<p id=p>report.pdf</p><button onclick="if (confirm('Delete report.pdf?')) p.remove()">Delete</button>
    <button onclick="alert('Saved'); p.textContent = 'kept'">Keep</button>`);
  const view = await act({action: "read"}), steps = ["Delete", "Keep"].map(name => ({action: "click", ref: refOf(view, name)}));
  const asked = await act({action: "steps", steps});
  assert.equal(asked.done, 0);
  assert.match(asked.error, /asked "Delete report.pdf\?" and was answered no/);
  const told = await act(steps[1]);
  assert.deepEqual([told.error, told.dialog], [undefined, "Saved"]);
  // It is reported once.
  assert.equal((await act({action: "read"})).dialog, undefined);
});

test("Chromium: a click that is still waiting for the site is not reported as lost", chrome, async t => {
  const {page, act} = await chromium(t);
  await page.context().setOffline(false);
  const save = async answers => {
    await page.unrouteAll();
    await page.route("**/*", async route => { if (await answers) await route.fulfill({body: "ok", headers: {"access-control-allow-origin": "*"}}); });
    await page.setContent(`<p id=p>Draft</p><button onclick="fetch('http://site.test/save').then(() => { p.textContent = 'Saved'; })">Save</button>`);
    return act({action: "click", ref: refOf(await act({action: "read"}), "Save")});
  };
  const soon = await save(new Promise(resolve => setTimeout(resolve, 600, true)));
  assert.match(soon.text ?? soon.changes, /Saved/);
  assert.match((await save(false)).changes, /still waiting for the site/);
});

test("Chromium: boxes drawn by their label and editors show what is in them", chrome, async t => {
  const {page, act} = await chromium(t);
  await page.setContent(`<style>label{display:block} .own{display:none} .own + label::before{content:"";display:inline-block;width:12px;height:12px;border:1px solid}</style>
    <input type=checkbox class=own id=a><label for=a>Email alerts</label><input type=checkbox disabled checked aria-label="Always on">
    <div role=textbox contenteditable=true aria-label=Body><p>Dear Ann</p><p>See you at 5</p></div>
    <select aria-label=Children><option value=1>0</option><option value=2>1</option></select>`);
  let view = await act({action: "read"});
  assert.match(view.text, /\] checkbox Email alerts\n/);
  assert.match(view.text, /checkbox Always on \(checked\)|Always on \(checked\)/);
  assert.match(view.text, /textbox Body = Dear Ann See you at 5/);
  view = await act({action: "steps", steps: [{action: "click", ref: refOf(view, "Email alerts")}, {action: "type", ref: refOf(view, "Body"), text: "Hello"},
    // What an option is called, never the value behind it.
    {action: "select", ref: refOf(view, "Children"), value: "1"}]});
  assert.equal(view.error, undefined);
  assert.match(view.text ?? view.changes, /checkbox Email alerts \(checked\)[^]*Body = Hello[^]*Children = 1/);
});

test("Chromium: secret fields are known by any of their names, and what the owner typed by who typed it", chrome, async t => {
  const {page, act} = await chromium(t);
  const shows = async html => {
    await page.setContent(html);
    return (await act({action: "read"})).text.includes("V7");
  };
  for (const name of ["PIN", "apiToken", "cc_number", "Recovery phrase", "Access key", "校验码", "pwd", "Secret"]) {
    assert.equal(await shows(`<label>${name} <input value=V7></label>`), false, name);
    assert.equal(await shows(`<label>Value <input name="${name}" value=V7></label>`), false, name);
  }
  assert.equal(await shows("<div>Card number</div><div><input value=V7></div>"), false);
  for (const name of ["Secretary", "Hotpot", "Footprint", "Photo path", "Public key"]) assert.equal(await shows(`<label>${name} <input value=V7></label>`), true, name);
  assert.equal(await shows("<label>Cc <input id=cc-recipients value=V7></label>"), true);
  await page.setContent("<label>Reply <input id=reply></label>");
  await page.focus("#reply");
  await act({owner: true, action: "type", text: "V7"});
  assert.match((await act({action: "read"})).text, /Reply = \(hidden\)/);
});

test("half an emoji never leaves the browser", async () => {
  const sent = await reply(async () => ({text: "party \ud83c", steps: [{name: "\udf89 party"}]}), '{"action":"read"}');
  assert.deepEqual(JSON.parse(sent), {text: "party \ufffd", steps: [{name: "\ufffd party"}]});
});
