"use strict";
// What a reference has to survive and what it must not, on pages like those people use.
// Runs in a real browser: CHROME=<path> node --test computer/references.test.cjs
const assert = require("node:assert/strict");
const test = require("node:test");
const { browserActions, withSteps } = require("./server.cjs");

const chrome = {skip: !process.env.CHROME};
let browser;
test.before(async () => {
  if (process.env.CHROME) browser = await require("playwright-core").chromium.launch({executablePath: process.env.CHROME});
});
test.after(() => browser?.close());

async function open(t) {
  const context = await browser.newContext();
  t.after(() => context.close());
  context.setDefaultTimeout(5000);
  const page = await context.newPage();
  return {context, page, act: withSteps(browserActions(context, "e"))};
}

/** The nth reference whose line contains `words`. */
function ref(result, words, n = 0) {
  const lines = (result.text ?? result.changes).split("\n").filter(l => /^[+ ]*\[e\d+\]/.test(l) && l.includes(words));
  assert.ok(lines[n], `no control "${words}" in\n${result.text ?? result.changes}`);
  return lines[n].match(/\[(e\d+)\]/)[1];
}

const long = "Read this carefully before you go on. ".repeat(8);
/** Says in the title what was done, and to which record. */
const does = what => `onclick="document.title += '${what} '; return false"`;
const button = (name, who) => `<button ${does(name + " " + who)}>${name}</button>`;

// The page as it was read, and the same page for another record: [page of a record, control, first, second].
const REPLACED = {
  "a table down to one row, links in one cell": [n => `<h1>Requests</h1><table><tr><th>Name<th>Amount<th></tr>
    <tr><td>${n}<td>$90<td><a href="#" ${does("Approve " + n)}>Approve</a> <a href="#">Reject</a></tr></table>`, "Approve"],
  "clickable words in one cell": [n => `<table><tr><td>${n}<td>$90<td><span style="cursor:pointer" ${does("Approve " + n)}>Approve</span>
    <span style="cursor:pointer">Reject</span></tr></table>`, "Approve"],
  "a status beside the button in its cell": [n => `<h1>Leave</h1><table><tr><td>${n}<td>Pending ${button("Approve", n)}</tr></table>`, "Approve"],
  "a panel that names the person above the status": [n => `<h1>Applicants</h1><div><div>${n}</div><div><span>Pending</span> ${button("Approve", n)}</div></div>`, "Approve"],
  "a card whose title is a link": [n => `<h1>Orders</h1><div><h3><a href="#">Order of ${n}</a></h3><div><span>Unpaid</span> ${button("Cancel", n)}</div></div>`, "button Cancel"],
  "a drawer with a section heading": [n => `<h1>Orders</h1><div><h2>Order of ${n}</h2><section><h3>Refund</h3><p>To the original card</p>${button("Refund", n)}</section></div>`, "button Refund"],
  "a dialog with a box beside its buttons": [n => `<h1>Projects</h1><p>${long}</p><div role=dialog aria-label=Confirm><p>Delete project ${n}?</p>
    <div><label><input type=checkbox> Do not ask again</label>${button("Delete", n)}</div></div>`, "button Delete"],
  "a total far above the button": [n => `<h1>Checkout</h1><p>${long}</p><div>Order total ${n}</div>
    <div><div>By ordering you accept our <a href="/terms">terms</a>.</div>${button("Place order", n)}</div>`, "Place order", "$10.00", "$900.00"],
  "a total in a long block": [n => `<h1>Checkout</h1><div>Total ${n}<p>${long}</p>Ships tomorrow ${button("Pay", n)}</div>`, "Pay", "$10.00", "$900.00"],
  "a picture that names the person": [n => `<h1>Requests</h1><div><img alt="${n}" src="data:,">${button("Accept", n)}</div>`, "Accept"],
  "a detail page": [n => `<h1>Invoice ${n}</h1><p>${long}</p>${button("Void", n)}`, "Void", "17", "18"],
  "a month": [n => `<h1>Trip</h1><div>${n} 2027</div><div>${[1, 2, 3].map(d => button(d, n)).join("")}</div>`, "button 2", "March", "April"],
};

for (const [name, [page, control, first = "Ann Lee", second = "Bob Tan"]] of Object.entries(REPLACED)) {
  test(`refused: ${name}`, chrome, async t => {
    const {page: tab, act} = await open(t);
    await tab.setContent("<body></body>");
    const show = n => tab.evaluate(html => { document.body.innerHTML = html; }, page(n));
    await show(first);
    const click = {action: "click", ref: ref(await act({action: "read"}), control)};
    // The same record drawn again is still the same record.
    await show(first);
    assert.equal((await act(click)).error, undefined);
    assert.match(await tab.title(), new RegExp(first.replace("$", "\\$")));
    await show(second);
    // Whoever reads in between does not make the new page the agreed one.
    await act({action: "read"});
    assert.ok((await act(click)).error);
    assert.doesNotMatch(await tab.title(), new RegExp(second.replace("$", "\\$")));
  });
}

// All of these were found by references.fuzz.cjs.
const CONFUSED = {
  "a record that differs by its number": [["Order 17 $10"], ["Order 18 $10"]],
  "a record that differs by its number, in Chinese": [["第3章 $10"], ["第4章 $10"]],
  "one more button on top of a lone one": [["beta $900"], ["alpha $90", "beta $900"]],
  "a long record": [["Ann Lee $90 " + long], ["Cid Ong $90 " + long]],
  "a panel changes while the name stays in the list beside it": [["Dan Ho $900", "Bob Tan $5"], ["Ann Lee $900", "Dan Ho $900"], 1],
};
for (const [name, [before, after, panel]] of Object.entries(CONFUSED)) {
  for (const layout of panel ? ["panel"] : ["button first", "text first", "cards"]) {
    test(`refused: ${name}, ${layout}`, chrome, async t => {
      const {page, act} = await open(t);
      const one = said => `<button onclick="document.title = '${said.slice(0, 12)}'">Approve</button>`;
      const show = said => page.evaluate(html => { document.body.innerHTML = "<h1>Requests</h1>" + html; }, {
        "button first": said.map(s => `${one(s)}<p>${s}</p>`).join(""), "text first": said.map(s => `<p>${s}</p>${one(s)}`).join(""),
        cards: said.map(s => `<div><div>${s}</div><div><span>Pending</span> ${one(s)}</div></div>`).join(""),
        panel: `<ul>${said.map(s => `<li>${s.split(" $")[0]}</li>`).join("")}</ul><div><div>${said[0]}</div><div><span>Late</span> ${one(said[0])}</div></div>`,
      }[layout]);
      await page.setContent("<body></body>");
      await show(before);
      const approve = {action: "click", ref: ref(await act({action: "read"}), "Approve")};
      await show(after);
      const {error} = await act(approve), title = await page.title();
      assert.ok(error ? title === "" : title === before[0].slice(0, 12), `clicked ${title}`);
    });
  }
}

const click = (words, n) => ({action: "click", words, n}), type = (words, text, n) => ({action: "type", words, text, n});
const hint = (label, text, then) => `<div><label>${label} <input oninput="this.closest('div').querySelector('small').textContent='${then}'"></label><small>${text}</small></div>`;
const cards = (n, more, gone) => `<div><div>${n} engineer</div>${more}<button onclick="this.textContent='${gone}'; document.title += '${n} '">Save</button></div>`;

// One list of steps on what was read once. Each has to go through to the end.
const FINISHED = {
  "a counter under a message": [`<h1>Contact</h1><form onsubmit="return false"><label>Name <input></label>
    <label>Message <textarea oninput="k.textContent = value.length + '/200'"></textarea></label><small id=k>0/200</small>${button("Send", "")}</form>`,
  [type("Name", "Ann"), type("Message", "Hello"), click("Send")]],
  "messages that go once a field is right": [`<h1>Join</h1><form onsubmit="return false">${hint("Email", "Email is required", "")}${hint("City", "City is required", "")}
    <div><label><input type=checkbox> I agree</label></div>${button("Create", "")}</form>`,
  [type("Email", "a@b.c"), type("City", "Osaka"), click("checkbox"), click("Create")]],
  "a long form with hints": [`<h1>Register</h1><form onsubmit="return false">${["First name", "Last name", "Company", "Job title", "Diet"]
    .map(l => hint(l, "Shown on your badge at the venue, so keep it short", "Looks good")).join("")}${button("Register", "")}</form>`,
  [...["First name", "Last name", "Company", "Job title", "Diet"].map(l => type(l, "x")), click("button Register")]],
  "a bar that counts what is ticked": [`<h1>Mail</h1><div><span id=k>0 selected</span> ${button("Archive", "")} <button>Delete</button></div>
    <table>${["Ann", "Bob", "Cid"].map(n => `<tr><td><input type=checkbox onchange="k.textContent = document.querySelectorAll(':checked').length + ' selected'"><td>${n}<td>Lunch with ${n}</tr>`).join("")}</table>`,
  [click("checkbox"), click("checkbox", 1), click("checkbox", 2), click("Archive")]],
  "a heading that counts the rows left": [`<h1>Inbox (3)</h1><ul>${["Ann", "Bob", "Cid"].map(n => `<li>${n} <button onclick="this.closest('li').remove();
    document.querySelector('h1').textContent = 'Inbox (' + document.querySelectorAll('li').length + ')'; document.title += '${n} '">Archive</button></li>`).join("")}</ul>`,
  [click("Archive"), click("Archive", 1), click("Archive", 2)]],
  "a stepper": [`<h1>Flights</h1>${["adult", "child"].map(n => `<div><div>${n}</div><div><button>-</button><span>1</span>
    <button aria-label="Add ${n}" onclick="this.previousElementSibling.textContent++">+</button></div></div>`).join("")}${button("Search", "")}`,
  [click("Add adult"), click("Add adult"), click("Add child"), click("Search")]],
  "questions that fold out": [`<h1>FAQ</h1>${["Refunds", "Shipping", "Returns"].map(n => `<div><button aria-expanded=false onclick="this.ariaExpanded = true;
    this.nextElementSibling.hidden = false; document.title += '${n} '">${n}</button><div hidden>${long}</div></div>`).join("")}`,
  [click("Refunds"), click("Shipping"), click("Returns")]],
  "cards whose button says it is done": [`<h1>Jobs</h1>${["Alpha", "Bravo", "Carol"].map(n => cards(n, `<p>${long}</p>`, "Saved")).join("")}`,
    [click("button Save"), click("button Save", 1), click("button Save", 2)]],
  "a filter that writes itself into the address": [`<h1>Flats</h1><p>${long}</p><form onsubmit="return false" oninput="history.replaceState(null, '', '?' + new URLSearchParams(new FormData(this)))">
    <div><label>District <input name=q></label></div><div><label><input type=checkbox name=pets> Pets</label></div>${button("Search", "")}</form>`,
  [type("District", "Bishan"), click("checkbox"), click("button Search")]],
  "a list of contents": [`<h1>Guide</h1><p>${long}</p><a href="#b">Part B</a><h2 id=b>Part B</h2><label>Name <input></label>${button("Send", "")}`,
    [click("link Part B"), type("Name", "x"), click("Send")]],
  "a list that opens when its field is entered": [`<h1>Trip</h1><label>To <input role=combobox aria-expanded=false onfocus="ariaExpanded = true; l.hidden = false"></label>
    <ul id=l role=listbox hidden><li role=option>Osaka</ul>`, [click("combobox"), type("combobox", "Osa")]],
  "a cart that adds up": [`<h1>Cart</h1><div>${["Tea", "Cup"].map(n => `<div><div>${n}</div><div>$10 each</div><label>Quantity <input type=number value=1 oninput="s.textContent = '$' + 10 * value"></label></div>`).join("")}
    <div>Subtotal <span id=s>$20</span></div></div><div><label>Coupon <input></label>${button("Apply", "")}</div>`,
  [type("Quantity", "2"), type("Quantity", "3", 1), type("Coupon", "XMAS")]],
  "tasks and how many are left": [`<h1>To do</h1><ul>${["Milk", "Rent", "Call"].map(n => `<li><label><input type=checkbox onchange="k.textContent = document.querySelectorAll('[type=checkbox]:not(:checked)').length + ' items left'"> ${n}</label></li>`).join("")}</ul>
    <div><span id=k>3 items left</span> ${button("Clear", "")}</div>`, [click("checkbox"), click("checkbox", 1), click("Clear")]],
};

for (const [name, [html, steps]] of Object.entries(FINISHED)) {
  test(`finished: ${name}`, chrome, async t => {
    const {context, page, act} = await open(t);
    await context.route("**/*", route => route.fulfill({contentType: "text/html", body: html}));
    await page.goto("http://site.test/");
    const view = await act({action: "read"});
    const result = await act({action: "steps", steps: steps.map(({words, n, ...step}) => ({...step, ref: ref(view, words, n)}))});
    assert.deepEqual([result.done, result.error], [steps.length, undefined]);
  });
}

test("finished: a clock runs beside the button", chrome, async t => {
  const {page, act} = await open(t);
  await page.setContent(`<h1>Checkout</h1><div><p>2 tickets, $80. Held for <span id=k>09:59</span></p>${button("Pay", "")}</div>
    <script>let s = 599; setInterval(() => { k.textContent = "0" + Math.floor(--s / 60) + ":" + String(s % 60).padStart(2, "0"); }, 200)</script>`);
  const pay = ref(await act({action: "read"}), "Pay");
  await page.waitForTimeout(1000);
  assert.equal((await act({action: "click", ref: pay})).error, undefined);
});

test("finished: rows say how long ago they came", chrome, async t => {
  const {page, act} = await open(t);
  await page.setContent("<body></body>");
  const show = m => page.evaluate(html => { document.body.innerHTML = html; }, `<h1>Feed</h1><ul>${["Ann", "Bob"].map((n, i) =>
    `<li><b>${n}</b> asked for the slides <time>${m + i} minutes ago</time> ${button("Reply", n)}</li>`).join("")}</ul>`);
  await show(2);
  const reply = ref(await act({action: "read"}), "Reply", 1);
  await show(3);
  assert.equal((await act({action: "click", ref: reply})).error, undefined);
  assert.equal(await page.title(), "Reply Bob");
});

test("a passage that rewrites itself ends the list, since it may be about something else now", chrome, async t => {
  const {page, act} = await open(t);
  await page.setContent(`<div role=dialog aria-label=Dates><div id=h>Select check-in</div><div>December 2026</div><div>${[24, 25, 26, 27].map(d =>
    `<button onclick="this.ariaPressed = true; h.textContent = '${d} Dec, now the day you leave'">${d}</button>`).join("")}</div></div>`);
  const view = await act({action: "read"}), days = ["24", "27"].map(d => ({action: "click", ref: ref(view, "button " + d)}));
  const result = await act({action: "steps", steps: days});
  assert.equal(result.done, 1);
  assert.match(result.error, /^Nothing was clicked/);
  // What it returns is enough to go on without reading the page again.
  assert.equal((await act({action: "click", ref: ref(result, "button 27")})).error, undefined);
});

test("a queue that moves on by itself takes one approval for one record", chrome, async t => {
  const {page, act} = await open(t);
  await page.setContent(`<h1>Review</h1><div><div id=who>Ann</div><div><span>Pending</span> <button id=ok>Approve</button></div></div>`);
  await page.evaluate(() => { const queue = ["Ann", "Bob"]; document.querySelector("#ok").onclick = () => { document.title += queue.shift(); document.querySelector("#who").textContent = queue[0]; }; });
  const approve = {action: "click", ref: ref(await act({action: "read"}), "Approve")};
  await act(approve);
  assert.ok((await act(approve)).error);
  assert.equal(await page.title(), "Ann");
});
