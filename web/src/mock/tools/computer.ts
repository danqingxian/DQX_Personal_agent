import { Rejected } from "../../api/errors";
import type { Frame, Info } from "../../views/Computer";

// 电脑 in the demo: no Chrome, so each picture is drawn here as an SVG with the same layout and
// click targets as the real pages in computer/desk/. The rules follow dqx/app/pages/computer.

const W = 1024;
const H = 768;
const TOP = 124; // below the reader's header
const ROW = 46;
const ROWS = Math.floor((H - TOP) / ROW);
const EARLY = "17:00 临河窗边";
const LATE = "19:00 靠墙内席";

const INFO: Info = {
  available: true,
  issue: "",
  targets: [{ id: "osaka", name: "大阪 · 汐灯晚餐", url: "", description: "虚构餐厅。看两个时段，选一个带回行程。这是演练，不会下单。" }],
};

// Invented prices for the demo task about Hangzhou. No real hotel.
const PASSAGE = {
  title: "杭州住宿报价（演示）",
  lines: [
    "以下价格是演示用的虚构数字，不代表任何真实酒店。",
    "湖滨片区",
    "湖滨一号店 · 大床房 860 元/晚，含早。",
    "湖滨一号店 · 双床房 900 元/晚，含早，离电梯近。",
    "湖滨一号店 · 步行到湖边 3 分钟，晚上散步方便。",
    "湖滨一号店 · 周末加收 120 元，节假日另议。",
    "湖滨二号店 · 大床房 780 元/晚，不含早。",
    "湖滨二号店 · 房间朝内院，安静，没有湖景。",
    "灵隐片区",
    "灵隐山居 · 双床房 720 元/晚，含早。",
    "灵隐山居 · 去寺里走路十分钟，离地铁远。",
    "灵隐山居 · 可以代订包车，半天 380 元。",
    "灵隐山居 · 没有电梯，房间在二楼。",
    "茶村片区",
    "茶村民宿 · 家庭房 650 元/晚，含两份早餐。",
    "茶村民宿 · 午饭可以在院子里吃，要提前一天说。",
    "茶村民宿 · 到高铁站开车 40 分钟。",
    "入住须知",
    "入住 14:00 以后，退房 12:00 以前。",
    "老人同行可以申请一楼，或离电梯近的房间。",
    "取消政策",
    "入住前三天取消，不收费。",
    "入住前一天取消，收一晚房费。",
    "当天取消或没有入住，收全部房费。",
    "付款方式",
    "到店付款，或提前转账锁定房间。",
    "联系方式",
    "请在订房平台留言，不接受电话预订。",
  ],
};

/** The furthest the passage scrolls: its last paragraphs fill the screen. */
const LAST = Math.max(0, PASSAGE.lines.length - ROWS);

interface Desk {
  kind: "osaka" | "snapshot";
  version: number;
  user: boolean;
  opened: boolean;
  choice: string;
  top: number;
  pins: number[];
  match: number;
}

const desks = new Map<string, Desk>();
let made = 0;

const refuse = (message: string): never => {
  throw new Rejected(422, { code: "invalid_request", message });
};
const esc = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const svg = (body: string) => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" font-family="-apple-system, PingFang SC, sans-serif">${body}</svg>`)}`;
const text = (x: number, y: number, size: number, fill: string, words: string, extra = "") => `<text x="${x}" y="${y}" font-size="${size}" fill="${fill}" ${extra}>${esc(words)}</text>`;
const heading = (line: string) => line.length < 36 && !/[.!?。！？，]$/.test(line);

/** DQX's pointer, drawn into the page the way computer/desk/desk.cjs does. */
function pointer(x: number, y: number, label: string): string {
  return `<path d="M${x + 2} ${y + 2}l0 18 5-5 4 9 4-2-4-8h8z" fill="#ffe8a3" stroke="#292524" stroke-linejoin="round"/><rect x="${x + 19}" y="${y + 19}" rx="8" width="${label.length * 16 + 70}" height="32" fill="#292524" stroke="#ffe8a3" stroke-width="2"/>${text(x + 31, y + 41, 16, "#fff", `DQX · ${label}`, 'font-weight="600"')}`;
}

function osakaText(d: Desk): string {
  const output = d.choice ? `已选 ${d.choice} · 2 位。仅记录偏好，未预约。` : "你更想坐在窗边，还是晚一点到？点选后可以改。";
  const slots = d.opened ? ["17:00", "临河窗边　·　18:30 前离席", "19:00", "靠墙内席　·　20:30 前离席", output] : ["查看可选时段→"];
  return ["汐灯", "大阪 · 中之岛　/　晚餐", "12 月 31 日　2 位　·　日本当地时间", "两人套餐共 12,000 日元。每桌用餐 90 分钟。", ...slots, "DQX 本机演练　/　餐厅、时段与价格均为虚构。不会联系餐厅、预约或付款。"].join("\n");
}

function osakaImage(d: Desk): string {
  const slot = (x: number, time: string, where: string, picked: boolean) =>
    `<rect x="${x}" y="383" width="433" height="120" rx="13" fill="${picked ? "#dcebd5" : "#fffdf7"}" stroke="${picked ? "#206350" : "#c5cec2"}" stroke-width="2"/>${text(x + 27, 440, 42, "#193e3e", time, 'font-family="Georgia, serif"')}${text(x + 27, 483, 20, "#193e3e", where)}`;
  const body = d.opened
    ? slot(68, "17:00", "临河窗边　·　18:30 前离席", d.choice === EARLY) +
      slot(523, "19:00", "靠墙内席　·　20:30 前离席", d.choice === LATE) +
      `<rect x="68" y="527" width="888" height="58" fill="#f4e5cb"/><rect x="68" y="527" width="5" height="58" fill="#c58b4d"/>` +
      text(95, 563, 20, "#6e451e", d.choice ? `已选 ${d.choice} · 2 位。仅记录偏好，未预约。` : "你更想坐在窗边，还是晚一点到？点选后可以改。")
    : `<rect x="68" y="383" width="888" height="80" rx="13" fill="#185451"/>${text(98, 432, 26, "#fff", "查看可选时段")}${text(916, 432, 26, "#fff", "→")}`;
  const label = d.user ? "" : !d.opened ? "查看时段" : d.choice ? "已读回" : "等你选";
  return svg(
    `<rect width="${W}" height="${H}" fill="#f8f4e9"/><rect width="${W}" height="236" fill="#174d51"/><circle cx="860" cy="101" r="54" fill="#ffda94"/>` +
      text(68, 128, 66, "#fff8df", "汐灯", 'font-family="Songti SC, serif" letter-spacing="16"') +
      text(68, 190, 20, "#fff8df", "大阪 · 中之岛　/　晚餐", 'letter-spacing="3"') +
      text(68, 312, 36, "#193e3e", "12 月 31 日　", 'font-family="Songti SC, serif"') +
      text(300, 310, 20, "#546561", "2 位　·　日本当地时间") +
      text(68, 352, 20, "#193e3e", "两人套餐共 12,000 日元。每桌用餐 90 分钟。") +
      body +
      `<rect x="68" y="700" width="888" height="1" fill="#bebfb0"/>` +
      text(68, 738, 18, "#5e6d67", "DQX 本机演练　/　餐厅、时段与价格均为虚构。不会联系餐厅、预约或付款。") +
      (label ? pointer(761, d.opened ? 610 : 423, label) : ""),
  );
}

function readerImage(d: Desk): string {
  const rows = PASSAGE.lines.slice(d.top, d.top + ROWS).map((line, i) => {
    const n = d.top + i + 1;
    const y = TOP + i * ROW;
    const pinned = d.pins.includes(n);
    const back = pinned ? `<rect x="76" y="${y}" width="904" height="${ROW - 2}" rx="6" fill="#fee5a7"/>` : "";
    const ring = d.match === n ? `<rect x="77.5" y="${y + 1.5}" width="901" height="${ROW - 5}" rx="6" fill="none" stroke="#287b69" stroke-width="3"/>` : "";
    const number = pinned ? `<rect x="${60 - String(n).length * 10}" y="${y + 12}" width="${String(n).length * 10 + 12}" height="24" rx="8" fill="#b44c2d"/>` : "";
    return back + ring + number + text(66, y + 30, 16, pinned ? "#fff" : "#687973", String(n), 'text-anchor="end" font-family="ui-monospace, monospace"') + text(94, y + 30, heading(line) ? 23 : 20, pinned ? "#422e12" : "#243c36", line, heading(line) ? 'font-weight="600"' : "");
  });
  return svg(
    `<rect width="${W}" height="${H}" fill="#fffdf6"/>` +
      rows.join("") +
      `<rect width="${W}" height="100" fill="#184f49"/>` +
      text(49, 60, 27, "#fff", PASSAGE.title) +
      text(975, 58, 18, "#e0ebdb", "只读快照　·　接管后点段落标记，再点取消", 'text-anchor="end"'),
  );
}

/** One picture in the server's shape (dqx/app/pages/computer/window.py, Window.result). */
function frame(session: string, d: Desk, matched?: number): Frame {
  const base = { session, version: d.version, owner: d.user ? "user" : "dqx", title: "", url: "", width: W, height: H, truncated: false } as const;
  if (d.kind === "osaka") {
    const canNext = !d.opened && !d.user;
    const page = osakaText(d);
    let note = "这是演练。下一步只查看这家虚构餐厅的双人时段。";
    if (d.opened && d.choice) note = `已选 ${d.choice}，没有预约。${d.user ? "可以改选，选好后交还给 DQX。" : "可以带回行程。"}`;
    else if (d.opened) note = `17:00 能坐窗边，19:00 可以晚点到。${d.user ? "请点选一个时段。" : "我先停在这里，请接管后选择。"}`;
    const title = "汐灯 · 大阪双人晚餐（本机演练）";
    return { ...base, target: "osaka", title, image: osakaImage(d), text: page, canNext, needsOwner: d.opened && !d.choice && !d.user, note, source: { type: "text", name: title, text: page } };
  }
  const total = PASSAGE.lines.length;
  const first = d.top + 1;
  const end = Math.min(total, d.top + ROWS);
  const pins = [...d.pins].sort((a, b) => a - b);
  const visible = PASSAGE.lines.slice(d.top, end).join("\n");
  let note = `第 ${first}–${end} 段，共 ${total} 段。`;
  let caption = `画面内第 ${first}–${end} 段`;
  if (pins.length) {
    caption = pins.length <= 12 ? `已标记第 ${pins.join("、")} 段` : `已标记 ${pins.length} 段`;
    note += `${caption}，只带回标记原文。`;
  } else note += d.user ? "点击一段即可标记，再点一次取消。" : "接管后可点选原文。不标记时带回画面内的段落。";
  if (matched !== undefined) note = (matched ? `定位到第 ${matched} 段。` : "未找到，请缩短关键词。") + note;
  const body = pins.length ? pins.map((n) => PASSAGE.lines[n - 1]).join("\n") : visible;
  return {
    ...base,
    target: "snapshot",
    title: PASSAGE.title,
    image: readerImage(d),
    text: visible,
    canNext: d.top < LAST && !d.user,
    needsOwner: false,
    note,
    first,
    last: end,
    total,
    pinned: pins,
    source: { type: "text", name: `${PASSAGE.title} · 摘录`, text: `《${PASSAGE.title}》 · ${caption}\n${body}` },
  };
}

function open(kind: Desk["kind"]): Frame {
  if (desks.size >= 4) refuse("已打开四个隔离浏览器。请先关掉一个。");
  const session = `demo-${++made}`;
  const d: Desk = { kind, version: 1, user: false, opened: false, choice: "", top: 0, pins: [], match: 0 };
  desks.set(session, d);
  return frame(session, d);
}

function act(body: Record<string, unknown>): unknown {
  const session = String(body.session ?? "");
  const d = desks.get(session) ?? refuse("这个浏览器已关闭或过期。请重新打开。");
  const action = body.action;
  if (action !== "read" && body.version !== d.version) refuse("画面有变化，请刷新后再操作。");
  if (action === "close") {
    desks.delete(session);
    return { closed: true };
  }
  if ((action === "release" || action === "click" || action === "scroll") && !d.user) refuse("请先接管浏览器。");
  if ((action === "takeover" || action === "next" || action === "extract") && d.user) refuse("浏览器已由你接管，请先交还。");
  if (action === "read") return frame(session, d);
  if (action === "extract") return frame(session, d).source;
  let matched: number | undefined;
  switch (action) {
    case "takeover":
    case "release":
      d.user = action === "takeover";
      break;
    case "next":
      if (d.kind === "osaka" ? d.opened : d.top >= LAST) refuse("当前页面需要你的选择，或已读到末尾。");
      if (d.kind === "osaka") d.opened = true;
      else d.top = Math.min(LAST, d.top + Math.round(600 / ROW));
      break;
    case "scroll": {
      const dy = Number(body.dy);
      if (d.kind === "snapshot") d.top = Math.min(LAST, Math.max(0, d.top + Math.sign(dy) * Math.max(1, Math.round(Math.abs(dy) / ROW))));
      break;
    }
    case "click":
      click(d, Number(body.x), Number(body.y));
      break;
    case "locate": {
      if (d.kind !== "snapshot") refuse("请先打开一份材料。");
      const needle = String(body.query ?? "").toLowerCase();
      const hits = PASSAGE.lines.flatMap((line, i) => (line.toLowerCase().includes(needle) ? [i + 1] : []));
      matched = hits.find((n) => n > d.match) ?? hits[0] ?? 0;
      d.match = matched;
      if (matched) d.top = Math.min(LAST, matched - 1);
      break;
    }
    default:
      refuse("这次浏览器操作不可用。");
  }
  d.version += 1;
  return frame(session, d, matched);
}

function click(d: Desk, x: number, y: number): void {
  if (d.kind === "snapshot") {
    const n = d.top + Math.floor((y - TOP) / ROW) + 1;
    if (y < TOP || n > PASSAGE.lines.length) return;
    d.pins = d.pins.includes(n) ? d.pins.filter((p) => p !== n) : [...d.pins, n];
  } else if (!d.opened && y >= 383 && y <= 463) d.opened = true;
  else if (d.opened && y >= 383 && y <= 503) d.choice = x < W / 2 ? EARLY : LATE;
}

/** Demo answers for this screen's page tools, keyed by the path after `/api`. */
export const GET: Record<string, unknown> = { "/computer": INFO };

/** Demo writes. Return undefined for a path this screen does not own. */
export function POST(path: string, body: unknown): unknown {
  if (path !== "/computer") return undefined;
  const fields = (body ?? {}) as Record<string, unknown>;
  if (fields.action === "open") return fields.target === "osaka" ? open("osaka") : refuse("请从可用的浏览器资料中选择。");
  // The demo cannot see the demo tasks' sources, so every passage it opens is the same invented one.
  if (fields.action === "snapshot") return open("snapshot");
  return act(fields);
}
