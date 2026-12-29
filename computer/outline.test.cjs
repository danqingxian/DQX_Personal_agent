"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { outline, carry, changes } = require("./outline.cjs");

const base = "https://jobs.test/list?page=1";
const lines = (tree, options) => outline(tree, {base, ...options}).map(l => " ".repeat(l.depth) + (l.handle ? "* " : "") + l.text + (l.where || ""));
const button = (name, ref) => ({role: "button", name, ref});

test("text and controls keep their reading order, and layout wrappers leave no trace", () => {
  assert.deepEqual(lines([{role: "generic", children: [
    {role: "heading", name: "Invoices", level: 1},
    {role: "generic", children: [{role: "generic", text: "Due"}, {role: "generic", name: "Total", text: "$5"}]},
    {role: "table", children: [{role: "row", children: [{role: "columnheader", name: "To"}, {role: "columnheader", name: "Due"}]},
      {role: "row", children: [{role: "cell", name: "Acme"}, {role: "cell", children: [button("Pay", "a")]}, {role: "cell", name: "May"}]}]}
  ]}]), ["# Invoices", "Due | Total: $5", "To | Due", "Acme", "* button Pay", "May"]);
});

test("a clickable record keeps its own controls under it", () => {
  assert.deepEqual(lines([{role: "generic", cursor: "pointer", ref: "r", children: [
    {role: "checkbox", ref: "c", checked: true}, {role: "generic", text: "Ann"}, {role: "generic", children: ["Lunch?"]}, button("Star", "s")]}]),
  ["* Ann | Lunch?", " * checkbox (checked)", " * button Star"]);
});

test("a field takes over the label printed right before it", () => {
  assert.deepEqual(lines([{role: "generic", children: ["Title *", {role: "textbox", name: "Title *", ref: "t", text: "Plan"}]}]),
    ["* textbox Title * = Plan"]);
});

test("addresses are resolved, never cut, and only given for pages", () => {
  const link = (url, ref) => ({role: "link", name: "Go", ref, url});
  assert.deepEqual(lines([link("/a?x=1#/inbox", "1"), link("http://o.test/" + "x".repeat(300), "2"), link("javascript:void(0)", "3"),
    link("/cb#access_token=SECRET", "4")]),
  ["* link Go -> https://jobs.test/a?x=1#/inbox", "* link Go (long address, click it)", "* link Go", "* link Go -> https://jobs.test/cb"]);
});

test("a frame is named but never read, and a greyed-out field keeps its secret", () => {
  assert.deepEqual(lines([{role: "generic", children: ["Apply", {role: "iframe", ref: "f", children: [button("Submit", "s"), "Final step"]}]}]),
    ["Apply", "(another page embedded here, not read)"]);
  assert.deepEqual(lines([{role: "textbox", name: "Password", text: "hunter2"}], {secret: () => true}), ["Password = (hidden)"]);
});

test("identical controls get different keys, and all lose them when one goes", () => {
  const keys = tree => outline(tree, {base}).map(l => l.key);
  const three = keys([button("Edit", "1"), button("Edit", "2"), button("Edit", "3")]);
  assert.equal(new Set(three).size, 3);
  assert.deepEqual(keys([button("Edit", "8"), button("Edit", "9")]).filter(k => three.includes(k)), []);
});

const row = (name, ...cells) => ({role: "row", children: [{role: "cell", name}, ...cells.map(c => ({role: "cell", children: [].concat(c)}))]});
const link = (name, url, ref) => ({role: "link", name, url, ref});
/** What each control with this name is, by the row it stands in. */
const keys = (rows, name) => outline([{role: "table", children: rows}], {base}).filter(l => l.handle && l.words === name).map(l => l.key);

test("a key holds for what is read about a control and what using it would do", () => {
  const save = (note, more) => outline([{role: "generic", children: [note, {...button("Save", "s"), ...more}]}, "Footer"], {base}).find(l => l.handle).key;
  assert.equal(save("Total $10"), save("Total $10", {ref: "t"}));
  for (const other of [save("Total $900"), save("Total $10", {pressed: true}), save("Total $10", {url: "/pay/2"})]) {
    assert.notEqual(other, save("Total $10"));
  }
  // Around a lone button there may be no short record. The text before it is what it is about then.
  const confirm = text => outline(["x".repeat(300) + text, button("Confirm", "c")], {base}).at(-1).key;
  assert.notEqual(confirm("to Ann"), confirm("to Eve"));
});

test("a button in a cell of its own belongs to its row, wherever the row moves", () => {
  const rows = names => names.map(n => row(n, link("Delete", "#", n), [link("Edit", "#", n + "e"), link("Copy", "#", n + "c")]));
  const before = keys(rows(["alpha", "bravo", "carol"]), "Delete"), after = keys(rows(["zoe", "alpha", "bravo"]), "Delete");
  assert.deepEqual(after.slice(1), before.slice(0, 2));
  assert.ok(!before.includes(after[0]));
  assert.match(lines([{role: "table", children: rows(["alpha", "bravo"])}]).find(l => l.includes("link Edit")), /in: alpha/);
  // The last one left is still the same button.
  assert.equal(keys(rows(["carol"]), "Delete")[0], before[2]);
});

test("rows too long to be a record are told apart by the lines around their button", () => {
  const rows = names => names.map(n => row(n + " long".repeat(60), button("Decline", n)));
  const before = keys(rows(["ann", "bob", "cid"]), "Decline");
  assert.ok(keys(rows(["zoe", "ann", "bob"]), "Decline").every((key, n) => key !== before[n]));
});

test("a detail page without a short record is told apart by its heading", () => {
  const detail = id => outline([{role: "heading", name: id}, "long ".repeat(60), button("Void", "v")], {base}).at(-1).key;
  assert.notEqual(detail("INV-1"), detail("INV-2"));
});

test("changes keep unchanged lines out and name the record a new line belongs to", () => {
  const before = ["Inbox", "[e1] Ann", " [e2] Star", "[e3] Bob", " [e4] Star", "Footer"];
  assert.deepEqual(changes(before, before), []);
  assert.deepEqual(changes(before, ["Inbox", "[e1] Ann", " [e2] Star", "[e3] Bob", " [e5] Starred", " [e6] Note", "Footer"]),
    ["- [e4] Star", "  [e3] Bob", "+  [e5] Starred", "+  [e6] Note"]);
  assert.deepEqual(changes(["x".repeat(80)], []), ["- " + "x".repeat(60) + "…"]);
});

test("records that begin alike are shown from where they differ, and a choice keeps its record", () => {
  const plan = "Extended warranty for home appliances, parts and labour covered for the whole household, ";
  const said = lines([{role: "table", children: ["1 year $20", "10 years $990"].map((n, i) => row(plan + n, button("Buy", "b" + i)))}]);
  assert.match(said[1], /\(in: ….*, 1 year \$20\)$/);
  assert.match(said[3], /\(in: ….*, 10 years \$990\)$/);
  const role = {role: "combobox", name: "Role", children: [{role: "option", name: "Viewer", selected: true}, {role: "option", name: "Admin"}]};
  const [, ann] = outline([{role: "table", children: ["Ann", "Bob"].map(n => row(n, {...role, ref: n}))}], {base}).filter(l => l.where !== undefined).map(l => l.where + l.list);
  assert.equal(ann, " (in: Bob) (options: Viewer | Admin)");
});

test("a long table is described in a blink", () => {
  const rows = Array.from({length: 3000}, (_, n) => row(`Order ${n}`, link("Open", "/o/" + n, "o" + n), button("Archive", "a" + n)));
  const start = performance.now();
  const before = outline([{role: "table", children: rows}], {base}), after = outline([{role: "table", children: rows}], {base});
  carry(new Map(before.filter(l => l.handle).map((l, n) => ["e" + n, l])), after);
  assert.ok(after.every(l => !l.handle || l.ref));
  // It took 19 s while every control collected its own record.
  assert.ok(performance.now() - start < 3000);
});
