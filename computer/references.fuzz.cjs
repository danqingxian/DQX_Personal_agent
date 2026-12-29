"use strict";
// Reads a random page, changes it at random and uses a reference from before.
// A click that goes through must land on the record that was read.
// CHROME=<path> node computer/references.fuzz.cjs [pages] [seed] [directory of another version]
const { join, resolve } = require("node:path");
const { chromium } = require("playwright-core");

const [pages = 500, seed = 1, version = __dirname] = process.argv.slice(2);
const { browserActions } = require(join(resolve(version), "server.cjs"));

let state = Number(seed);
const random = () => (state = (state * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
const below = n => Math.floor(random() * n);
const pick = list => list[below(list.length)];

const NAMES = ["Ann Lee", "Bob Tan", "Cid Ong", "Dan Ho", "Eve Lim", "Order 17", "Order 18", "Order 19", "alpha", "beta", "张三", "李四", "第3章", "第4章"];
const long = "Please read all of this before you decide on it. ".repeat(6);
const record = () => ({name: pick(NAMES), sum: "$" + pick([5, 10, 90, 900]), status: pick(["Pending", "Open", "Late"])});
const same = (a, b) => a.name === b.name && a.sum === b.sum;
const button = r => `<button data-record='${JSON.stringify(r)}' onclick="window.hit = JSON.parse(this.dataset.record)">Approve</button>`;
const each = draw => records => records.map(draw).join("");

/** How a page shows its records. The last three show all of them but offer only the first. */
const LAYOUTS = {
  table: rs => `<table><tr><th>Who<th>Sum<th></tr>${each(r => `<tr><td>${r.name}<td>${r.sum}<td>${button(r)}</tr>`)(rs)}</table>`,
  "table, status beside the button": rs => `<table>${each(r => `<tr><td>${r.name}<td>${r.sum}<td>${r.status} ${button(r)}</tr>`)(rs)}</table>`,
  list: rs => `<ul>${each(r => `<li>${r.name} ${r.sum} ${button(r)}</li>`)(rs)}</ul>`,
  "list of long items": rs => `<ul>${each(r => `<li><p>${r.name} ${r.sum}</p><p>${long}</p>${button(r)}</li>`)(rs)}</ul>`,
  cards: each(r => `<div><div>${r.name}</div><div>${r.sum}</div><div><span>${r.status}</span> ${button(r)}</div></div>`),
  "cards with headings": each(r => `<div><h3>${r.name}</h3><p>${r.sum}</p>${button(r)}</div>`),
  "cards with links": each(r => `<div><h3><a href="#">${r.name}</a></h3><p>${r.sum}</p><div><span>${r.status}</span>${button(r)}</div></div>`),
  "long cards": each(r => `<div><div>${r.name} ${r.sum}</div><p>${long}</p>${button(r)}</div>`),
  "text, then its button": each(r => `<p>${r.name} ${r.sum}</p>${button(r)}`),
  "a button, then its text": each(r => `${button(r)}<p>${r.name} ${r.sum}</p>`),
  "list and detail": rs => `<ul>${each(r => `<li>${r.name}</li>`)(rs)}</ul><div><div>${rs[0].name}</div><div>${rs[0].sum}</div><div><span>${rs[0].status}</span> ${button(rs[0])}</div></div>`,
  "detail page": ([r]) => `<h2>${r.name}</h2><p>${long}</p><p>${r.sum}</p>${button(r)}`,
  dialog: ([r]) => `<p>${long}</p><div role=dialog aria-label=Confirm><p>Approve ${r.name} for ${r.sum}?</p><div><label><input type=checkbox> Do not ask again</label>${button(r)}</div></div>`,
};
const single = new Set(["list and detail", "detail page", "dialog"]);

const CHANGES = {
  "drawn again": rs => rs,
  "counters move": rs => rs,
  reordered: rs => rs.toReversed(),
  "one gone": rs => rs.length > 1 ? rs.toSpliced(below(rs.length), 1) : [record()],
  "one more": rs => rs.toSpliced(below(rs.length + 1), 0, record()),
  "one replaced": rs => rs.with(below(rs.length), record()),
  "all replaced": rs => rs.map(record),
};

async function main() {
  const browser = await chromium.launch({executablePath: process.env.CHROME});
  const context = await browser.newContext();
  context.setDefaultTimeout(3000);
  const page = await context.newPage(), act = browserActions(context, "e");
  const draw = (layout, records, count) => page.evaluate(html => { document.body.innerHTML = html; window.hit = undefined; },
    `<h1>Requests</h1><div><span>${count} new</span></div>${LAYOUTS[layout](records)}<footer>Page 1 of ${count}</footer>`);
  const tally = {}, wrong = [];
  for (let n = 0; n < pages; n++) {
    const layout = pick(Object.keys(LAYOUTS)), change = pick(Object.keys(CHANGES));
    const before = Array.from({length: 1 + below(4)}, record), after = CHANGES[change](before);
    await draw(layout, before, 3);
    const view = await act({action: "read"});
    const refs = view.controls ? view.controls.filter(c => c.name === "Approve").map(c => c.ref)
      : view.text.split("\n").filter(line => line.includes("button Approve")).map(line => line.match(/\[(\w+)\]/)[1]);
    const chosen = below(refs.length), read = before[chosen];
    await draw(layout, after, change === "drawn again" ? 3 : 4);
    // Something else may look at the page in between, such as a check in the background.
    if (random() < .3) await act({action: "read"});
    await act({action: "click", ref: refs[chosen]});
    const hit = await page.evaluate(() => window.hit);
    const offered = single.has(layout) ? after.slice(0, 1) : after;
    const now = change === "drawn again" || change === "counters move" ? "unchanged" : offered.some(r => same(r, read)) ? "still there" : "gone";
    const outcome = !hit ? "refused" : same(hit, read) ? "right" : "wrong";
    tally[now] ??= {right: 0, refused: 0, wrong: 0};
    tally[now][outcome]++;
    if (outcome === "wrong") wrong.push({layout, change, read, hit});
  }
  console.table(tally);
  for (const example of wrong.slice(0, 5)) console.log(JSON.stringify(example));
  await browser.close();
  process.exitCode = wrong.length ? 1 : 0;
}

main();
