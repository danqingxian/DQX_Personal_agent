"use strict";
// Turns Playwright's accessibility tree into the page the agent reads: one line
// per thing in reading order, with a reference on everything it can operate.

const CONTROLS = new Set(["button", "checkbox", "combobox", "gridcell", "link", "listbox", "menuitem",
  "menuitemcheckbox", "menuitemradio", "option", "radio", "searchbox", "slider", "spinbutton",
  "switch", "tab", "textbox", "treeitem"]);
const FIELDS = new Set(["combobox", "searchbox", "slider", "spinbutton", "textbox"]);
const BOXES = new Set(["checkbox", "radio", "switch"]);
const TOGGLES = ["checked", "pressed", "selected", "expanded"];
// What pages keep their records in.
const UNITS = new Set(["row", "listitem", "article"]);
// A longer record changes too freely to be held against the controls in it.
const RECORD = 1000;
// Text without controls stays on one line up to this length.
const LINE = 160;

const flat = text => text.replace(/\s+/g, " ").trim();
/** Half an emoji cannot be sent anywhere. */
const clip = (text, most) => text.length > most ? text.slice(0, most).replace(/[\uD800-\uDBFF]$/, "") + "…" : text;
const join = parts => parts.map(flat).filter(Boolean).join(" | ");

function once(find) {
  const known = new Map();
  return node => {
    if (!known.has(node)) known.set(node, find(node));
    return known.get(node);
  };
}

/** The same a minute later, when "2 minutes ago" says 3. */
const still = text => text.replace(
  /\b(?:\d+|an?|a few) ?(?:s|m|h|d|sec|min|hr|second|minute|hour|day)s? ago\b|\bjust now\b|\d+ ?(?:秒|分钟|小时|天)前|刚刚/gi, "~");

const MONEY = /(?:[$€£¥￥]|\b(?:USD|SGD|HKD|EUR|CNY|RMB)) ?\d[\d,.]*|\d[\d,.]* ?(?:元|块|美元|(?:USD|SGD|HKD|EUR|CNY|RMB)\b)/g;

// Numbers that count or run, as in "3 selected", "1 of 20", "0/200", "(3)", "09:59" and 已选3项.
// One right after a word, as in "Order 17", "#17" and 第3章, says which it is.
const COUNTERS = /(?<=\bof )\d+|(?<![\p{L}\d#][ :#.№-]*)\d+|\d+(?:[:/]\d+)+|(?<=\p{Script=Han} ?)(?<!第 ?)\d+(?= ?(?!号)\p{Script=Han})/gu;

/** What a passage is about: its words and, for whoever is about to pay, its sums. Counters and clocks go on by themselves. */
function gist(text, sums) {
  const words = text.replace(MONEY, " ").replace(COUNTERS, " ").match(/[\p{L}\p{N}_-]+/gu) || [];
  return [...words, ...sums ? text.match(MONEY) || [] : []];
}

/**
 * `secret` tells whether a field's value must stay in the browser. Returns lines
 * of {depth, text}. A control's line also has `handle`, Playwright's reference,
 * `where` it is if others are called the same, the `list` of its options, and
 * what `carry` needs to recognise the same control on a later page.
 */
function outline(tree, {base, secret = () => false}) {
  const lines = [];
  let heads = [];

  const isControl = node => Boolean(node.ref) &&
    (CONTROLS.has(node.role) || node.cursor === "pointer");
  const isEntry = node => FIELDS.has(node.role) || BOXES.has(node.role);
  const children = node => node.children || [];
  // A frame shows another page, often another site's. It is named, never read:
  // nothing here or on an approval card would say whose words and buttons they are.
  const isFrame = node => node.role === "iframe";
  const holds = (node, test) => children(node).some(c => typeof c !== "string" && (test(c) || holds(c, test)));
  const holdsControl = node => holds(node, c => isFrame(c) || isControl(c));

  // A greyed-out field is no control, but what was typed into it is as secret as
  // ever. A box that is only drawn by its label has no reference of its own.
  function own(node) {
    if (BOXES.has(node.role)) return [`${node.name || ""} (${node.checked ? "" : "not "}checked)`];
    if (FIELDS.has(node.role)) return [label(node) + value(node)];
    return node.name && node.text && node.name !== node.text
      ? [`${flat(node.name)}: ${flat(node.text)}`] : [node.text || node.name || ""];
  }

  /** Text under a node, with the names of the controls in it that `include` accepts and without what `skip` does. */
  function words(node, include, skip = () => false) {
    if (typeof node === "string") return [node];
    if (isFrame(node)) return [];
    return [...own(node), ...children(node).filter(child => !skip(child)).flatMap(child =>
      typeof child === "string" || !isControl(child) ? words(child, include, skip) : include(child) ? [label(child)] : [])];
  }
  const text = once(node => {
    const parts = words(node, () => false).map(flat);
    // A box is drawn next to the words it is called by.
    return join(parts.map(part => {
      const [, name, state] = /^(.+) (\((?:not )?checked\))$/.exec(part) || [];
      return parts.includes(name) ? state : part;
    }));
  });
  // A link or a clickable title names its record. A button names what it does,
  // and its label may flip without the record changing.
  const names = child => child.role === "link" || !CONTROLS.has(child.role);
  const isDrawnBox = node => BOXES.has(node.role) && !isControl(node);
  const record = once(node => join(words(node, names, isDrawnBox)));
  const held = once(node => still(record(node)));
  // Hints and errors beside a field are about the field.
  const isEntryGroup = node => typeof node !== "string" && !isControl(node) && !UNITS.has(node.role) &&
    holds(node, isEntry) && !holds(node, c => isControl(c) && !isEntry(c));
  const loose = once(node => join(words(node, names, child => isDrawnBox(child) || isEntryGroup(child))));

  /** The texts around a control, from the inside out. The tree leaves out a wrapper with a single child, so they are counted too. */
  const passages = path => path.map(loose).filter((said, n, all) => said && said !== all[n + 1]).reverse();

  function label(node) {
    if (FIELDS.has(node.role)) return flat(node.name || node.placeholder || "");
    return flat(node.name || "") || (BOXES.has(node.role) ? "" : text(node));
  }

  function address(node) {
    if (!node.url) return "";
    let url;
    try { url = new URL(node.url, base); } catch { return ""; }
    if (!/^https?:$/.test(url.protocol)) return "";
    // What follows # is a route or, after a login, a token.
    if (!/^#!?\/[^?=]*$/.test(url.hash)) url.hash = "";
    // Half an address opens the wrong page. Clicking still works.
    return url.href.length > 300 ? " (long address, click it)" : ` -> ${url.href}`;
  }

  const options = node => FIELDS.has(node.role) ? children(node).filter(c => c.role === "option") : [];

  function value(node) {
    if (!FIELDS.has(node.role)) return "";
    if (options(node).length) return ` = ${join(options(node).filter(o => o.selected).map(o => o.name)) || "nothing"}`;
    if (!node.text) return "";
    // A field without a name goes by the words before it.
    return secret({...node, name: label(node) || lines.at(-1)?.words || ""}) ? " = (hidden)" : ` = ${flat(node.text)}`;
  }

  function control(node, depth, path, nested) {
    const name = label(node);
    const kind = CONTROLS.has(node.role) ? node.role + " " : "";
    // A visible label right before its field would say the same words twice.
    if (name && lines.at(-1)?.text === name && !lines.at(-1).handle) lines.pop();
    const flags = [...TOGGLES, "disabled"].filter(f => node[f]).map(f => ` (${f})`).join("");
    const list = options(node).length ? ` (options: ${join(options(node).map(o => o.name || ""))})` : "";
    const entry = isEntry(node);
    lines.push({
      depth, handle: node.ref, path, nested, entry, words: name, where: "", list,
      text: (kind + name).trim() + value(node) + address(node) + flags,
      heads: heads.filter(Boolean),
      called: node.role + " " + name,
      // A list opens as soon as its field is entered.
      about: JSON.stringify([node.role, still(name), node.url, value(node),
        TOGGLES.map(f => !(f === "expanded" && FIELDS.has(node.role)) && node[f] || false)]),
      within: record => path.some(node => held(node) === record),
      passage: ({height, step}) => [path.length < height ? "" : loose(path.at(-height)), passages(path)[step] || ""]
    });
    for (const child of children(node)) if (child.role !== "option" || child.ref) walk(child, depth + 1, [...path, node], true);
  }

  function plain(parts, depth) {
    const line = join(parts);
    if (line) lines.push({depth, text: line, words: line});
  }

  /** `inside` a control only its nested controls are new. Its text is its label. */
  function walk(node, depth, path, inside = false) {
    if (typeof node === "string") return inside || plain([node], depth);
    if (isFrame(node)) return inside || plain(["(another page embedded here, not read)"], depth);
    if (node.role === "heading") {
      heads = heads.slice(0, node.level || 1);
      heads[node.level || 1] = join(words(node, () => true));
    }
    if (isControl(node)) return control(node, depth, path, inside);
    const below = [...path, node];
    if (inside) return children(node).forEach(child => walk(child, depth, below, true));
    const line = text(node);
    if (!holdsControl(node) && (node.role === "row" || line.length <= LINE)) {
      return plain([node.role === "heading" ? "# " + line : line], depth);
    }
    if (/^(alert)?dialog$/.test(node.role)) plain([`${node.role} ${node.name || ""}:`], depth++);
    else plain(own(node), depth);
    // Neighbouring fragments of text belong on one line.
    let run = [];
    const flush = () => { plain(run, depth); run = []; };
    for (const child of children(node)) {
      const part = typeof child === "string" ? child
        : !isControl(child) && !holdsControl(child) && child.role !== "heading" && child.role !== "row" ? text(child) : null;
      if (part === null || part.length > LINE) {
        flush();
        walk(child, depth, below);
      } else {
        if (join([...run, part]).length > LINE) flush();
        run.push(part);
      }
    }
    flush();
  }

  /**
   * Which of the controls called the same this one is: the record it stands in,
   * or else the lines between its neighbours `before` and `after`. One without
   * either goes by the passages around it, which only have to stay about the same.
   */
  function place(line, before, after) {
    const {path, words: name, heads} = line;
    let unit = path.findLast(node => UNITS.has(node.role) && record(node) && record(node) !== name);
    if (!unit && (before || after)) {
      const shared = other => other ? path.findIndex((node, n) => node !== other.path[n]) : 0;
      const alone = [before, after].map(shared);
      unit = alone.includes(-1) ? undefined : path[Math.max(...alone)];
      if (unit && (!record(unit) || record(unit) === name)) unit = undefined;
      if (!unit) return {between: [before, after]};
    }
    if (unit && record(unit).length <= RECORD) return {unit: held(unit), said: record(unit)};
    // All of them count: the name in a panel may also stand in the list beside it.
    const near = [];
    for (let height = 1; height <= path.length; height++) {
      const node = path.at(-height), said = loose(node);
      if (said.length > RECORD) break;
      if (gist(said, true).length) near.push({height, step: passages(path).indexOf(said), said});
      if (/^(alert)?dialog$/.test(node.role)) break;
    }
    if (near.length) return {near, said: near.at(-1).said};
    const above = lines.slice(0, lines.indexOf(line)).findLast(l => !l.handle)?.words || "";
    return {above, said: above || heads.at(-1)};
  }

  for (const node of tree) walk(node, 0, []);

  const marked = lines.filter(line => line.handle);
  let sum;
  for (const line of lines) {
    // What is due stands above the button that pays it, often far above.
    if (line.handle) line.sum = line.entry || /^\["link/.test(line.about) ? undefined : sum;
    sum = line.words.match(MONEY)?.at(-1) ?? sum;
  }
  const at = new Map(lines.map((line, n) => [line, n]));
  for (const same of group(marked, line => line.called).values()) {
    same.forEach((line, n) => { line.place = place(line, same[n - 1], same[n + 1]); });
    const loners = same.filter(line => line.place.between);
    // The first and the last look no further for their words than the others have to.
    const reach = Math.max(...loners.slice(1).map((line, n) => at.get(line) - at.get(loners[n])));
    for (const line of loners) {
      const [before, after] = line.place.between.map(other => other && at.get(other)), own = at.get(line);
      const say = part => join(part.filter(l => !l.handle).map(l => l.words));
      const parts = [say(lines.slice(before === undefined ? Math.max(own - reach, 0) : before + 1, own)),
        say(lines.slice(own + 1, after ?? own + reach))];
      line.place = {parts: parts.map(part => gist(part, true).join(" ")), said: parts.filter(Boolean).map(part => clip(part, 60)).join(" … ")};
    }
    tell(same);
  }
  for (const line of marked) line.key = JSON.stringify([line.about, line.heads, line.sum, line.place.unit ?? line.place.parts ?? line.place.near?.map(passage => passage.said) ?? line.place.above]);
  for (const same of group(marked, line => line.key).values()) {
    // Nothing on the page tells these apart. Losing one makes all of them uncertain.
    if (same.length > 1) same.forEach((line, n) => { line.key += `#${n + 1}/${same.length}`; });
  }
  return lines;
}

function group(items, by) {
  const groups = new Map();
  for (const item of items) {
    if (!groups.has(by(item))) groups.set(by(item), []);
    groups.get(by(item)).push(item);
  }
  return groups;
}

/** Says of controls that are called the same which record each is in, for the agent and for whoever approves its use. */
function tell(same) {
  if (new Set(same.map(line => line.place.said)).size < 2) return;
  // Where headings tell them apart, they do it best.
  const last = same.map(line => line.heads.at(-1));
  const headed = same.every(line => line.place.parts) && new Set(last).size === same.length;
  const said = headed ? last : same.map(line => line.place.said || "");
  for (const alike of group(same.keys(), n => said[n].slice(0, 60)).values()) {
    // Long records often begin alike. Then the part that differs is the one to show.
    let from = 0;
    if (alike.some(n => said[n].length > 100) && new Set(alike.map(n => said[n])).size > 1) {
      while (alike.every(n => said[n][from] === said[alike[0]][from])) from++;
      from = Math.max(0, from - 30);
    }
    for (const n of alike) {
      if (said[n] && !same[n].nested) same[n].where = ` (in: ${from ? "…" : ""}${clip(said[n].slice(from), 100)})`;
    }
  }
}

/** Whether what was said about a control when it was read still holds for this one. */
function fits(told, line) {
  if (told.about !== line.about) return false;
  const {unit, parts, near, above} = told.place, money = !told.entry;
  if (unit !== undefined) return line.within(unit);
  if (parts) return told.key === line.key;
  if (String(told.heads) !== String(line.heads)) return false;
  const says = (text, said) => {
    const now = new Set(gist(text, money));
    return gist(said, money).every(word => now.has(word));
  };
  return near ? near.every(passage => line.passage(passage).some(text => says(text, passage.said)))
    : says(line.place.above ?? "", above);
}

/**
 * Gives the lines of a page read again the references they had. A reference
 * stands for what was read about a control, never for a node: pages rebuild
 * their nodes on every change, and reuse one for another record. It goes on as
 * long as all of that is still true, and of one control only.
 */
function carry(before, lines) {
  const marked = lines.filter(line => line.handle);
  const exact = new Map(marked.map(line => [line.key, line]));
  const take = (ref, told, line) => {
    line.ref = ref;
    // Once the other rows are gone, a control still has to be in the record it was read in.
    if (told.place.unit === undefined) return;
    line.place = told.place;
    line.where ||= told.where;
  };
  const rest = [];
  for (const [ref, told] of before) {
    const line = exact.get(told.key);
    if (line && fits(told, line)) take(ref, told, line);
    else rest.push([ref, told]);
  }
  const free = group(marked.filter(line => !line.ref), line => line.about), claims = new Map();
  for (const claim of rest) {
    const told = claim[1], fitting = (free.get(told.about) || []).filter(line => fits(told, line));
    // The sum can only rule a control out. Choosing between two by it would be a guess.
    if (fitting.length !== 1 || told.place.unit === undefined && told.sum !== fitting[0].sum) continue;
    claims.set(fitting[0], [...claims.get(fitting[0]) || [], claim]);
  }
  for (const [line, claimed] of claims) if (claimed.length === 1) take(...claimed[0], line);
}

/**
 * How a page got from `before` to `after`, both lists of lines, as "- gone" and
 * "+ new" lines in reading order. A new line inside an unchanged one follows it.
 */
function changes(before, after) {
  let top = 0, end = 0;
  const least = Math.min(before.length, after.length);
  while (top < least && before[top] === after[top]) top++;
  while (end < least - top && before.at(-1 - end) === after.at(-1 - end)) end++;
  const old = before.slice(top, before.length - end), now = after.slice(top, after.length - end);
  // Longest common subsequence, so that one inserted row is one line of change.
  const common = Array.from({length: old.length + 1}, () => new Uint32Array(now.length + 1));
  for (let i = old.length - 1; i >= 0; i--) {
    for (let j = now.length - 1; j >= 0; j--) {
      common[i][j] = old[i] === now[j] ? common[i + 1][j + 1] + 1 : Math.max(common[i + 1][j], common[i][j + 1]);
    }
  }
  const result = [];
  const depth = line => line.search(/\S|$/);
  let owner = -1;
  for (let i = 0, j = 0; i < old.length || j < now.length;) {
    if (i < old.length && j < now.length && old[i] === now[j]) { i++; j++; }
    else if (j === now.length || (i < old.length && common[i + 1][j] >= common[i][j + 1])) {
      // The reader has seen this line. Its start is enough to recognise it.
      result.push("- " + clip(old[i++].trim(), 60));
    }
    else {
      const at = top + j++;
      let parent = at;
      while (parent >= 0 && depth(after[parent]) >= depth(after[at])) parent--;
      if (parent >= 0 && parent !== owner && !result.includes("+ " + after[parent])) result.push("  " + after[parent]);
      owner = parent;
      result.push("+ " + after[at]);
    }
  }
  return result;
}

module.exports = { outline, carry, changes };
