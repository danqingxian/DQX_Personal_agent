import { Rejected } from "../../api/errors";

// 我的记录 in the demo: three invented books, dated around today, read out the way the server reads them.

type Row = { id: string; date: string; title: string; summary: string; text: string } & Record<string, unknown>;
type Book = { id: string; kind: string; title: string; version: number; updated: number; summary: string; rows: Row[]; text: string };

const CATALOG = [
  { id: "money-desk", title: "记账工作台", summary: "记下收支，按月份和类别看钱花在哪里。" },
  { id: "habit-tracker", title: "习惯打卡", summary: "选好一周里的几天，打卡、补签，看连续天数。" },
  { id: "travel-journal", title: "旅行手帐", summary: "排每日行程，勾行李清单，写下旅途见闻。" },
];

function day(offset: number): string {
  const d = new Date();
  d.setDate(d.getDate() + offset);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

const now = Date.now() / 1000;
const amount = (cents: number) => `${Math.floor(cents / 100)}.${String(cents % 100).padStart(2, "0")} 元`;

function money(): Book {
  const entries: [number, string, string, "expense" | "income", number][] = [
    [0, "早饭 豆浆油条", "餐饮美食", "expense", 1200],
    [0, "地铁", "交通出行", "expense", 600],
    [-1, "超市买菜", "餐饮美食", "expense", 8650],
    [-2, "电费", "居家账单", "expense", 21340],
    [-3, "", "工资收入", "income", 1250000],
    [-4, "电影票两张", "休闲娱乐", "expense", 9800],
    [-5, "感冒药", "健康医疗", "expense", 3560],
    [-6, "和朋友吃火锅", "餐饮美食", "expense", 26800],
    [-8, "打车去机场", "交通出行", "expense", 11200],
    [-9, "冬天的外套", "购物消费", "expense", 59900],
    [-12, "", "礼物红包", "income", 20000],
    [-15, "午饭", "餐饮美食", "expense", 3200],
    [-20, "宽带续费", "居家账单", "expense", 12000],
    [-33, "运动鞋", "购物消费", "expense", 42900],
    [-35, "", "工资收入", "income", 1250000],
    [-40, "体检", "健康医疗", "expense", 68000],
  ];
  const rows = entries.map(([offset, note, category, direction, cents], i): Row => {
    const date = day(offset);
    const summary = `${category} · ${direction === "income" ? "收入" : "支出"} ${amount(cents)}`;
    return { id: `m${i}`, date, title: note || category, cents, direction, category, summary, text: `${date} ${summary} ${note}`.trim() };
  });
  const sum = (d: string) => rows.filter((r) => r.direction === d).reduce((s, r) => s + (r.cents as number), 0);
  return {
    id: "demo-money",
    kind: "money-desk",
    title: "家里的账",
    version: 48,
    updated: now - 3_600,
    summary: `${rows.length} 笔 · 收入 ${amount(sum("income"))} · 支出 ${amount(sum("expense"))}`,
    rows,
    text: rows.map((r) => r.text).join("\n"),
  };
}

function habits(): Book {
  const list: [string, string, number, (i: number) => boolean][] = [
    ["好好喝水", "h1", -70, (i) => i % 6 !== 5],
    ["读几页书", "h2", -70, (i) => i > 0 && i % 3 !== 1],
    ["早点休息", "h3", -50, (i) => i % 5 < 2],
    ["出门走走", "h4", -20, (i) => i < 9 || i % 2 === 0],
  ];
  const rows = list.map(([title, id, start, on]): Row => {
    const checks = Array.from({ length: -start + 1 }, (_, i) => i)
      .filter(on)
      .map((i) => day(-i));
    const summary = `每天 · 已打卡 ${checks.length} 次`;
    return { id, date: checks[0] ?? day(start), title, summary, text: `${title} · ${day(start)} 起 · ${summary}`, start: day(start), checks, days: [0, 1, 2, 3, 4, 5, 6], time: "" };
  });
  return {
    id: "demo-habit",
    kind: "habit-tracker",
    title: "每天的小习惯",
    version: 112,
    updated: now - 86_400,
    summary: `${rows.length} 个习惯 · 共打卡 ${rows.reduce((s, r) => s + (r.checks as string[]).length, 0)} 次`,
    rows,
    text: rows.map((r) => r.text).join("\n"),
  };
}

function travel(): Book {
  const trips: { id: string; name: string; where: string; start: number; plans: string[][] }[] = [
    {
      id: "kyoto",
      name: "京都赏枫",
      where: "京都",
      start: 6,
      plans: [["14:20 落地，坐电车去酒店", "晚上在鸭川边走走"], ["清水寺 早点去人少", "二年坂吃抹茶"], [], ["岚山 小火车", "竹林小径"], []],
    },
    { id: "beach", name: "海边周末", where: "厦门", start: -40, plans: [["鼓浪屿 轮渡 9:30"], ["环岛路骑车", "沙坡尾吃晚饭"], ["上午收拾，下午回程"]] },
  ];
  const rows = trips.flatMap((t) =>
    t.plans.map((items, i): Row => {
      const date = day(t.start + i);
      const title = `${t.name} · ${date}`;
      return {
        id: `${t.id}:${date}`,
        date,
        title,
        trip: t.name,
        destination: t.where,
        planned: items.length,
        lines: items,
        summary: items.join(" · ") || "还没有安排",
        text: `${title} · ${t.where}\n${items.join("\n") || "还没有安排。"}`,
      };
    }),
  );
  return {
    id: "demo-travel",
    kind: "travel-journal",
    title: "京都赏枫",
    version: 9,
    updated: now - 3 * 86_400,
    summary: `${trips.length} 段旅程 · ${rows.length} 天 · ${rows.reduce((s, r) => s + (r.planned as number), 0)} 项安排`,
    rows,
    text: rows.map((r) => r.text).join("\n"),
  };
}

const BOOKS: Book[] = [money(), habits(), travel()];
const LIBRARY = { catalog: CATALOG, instances: BOOKS.map(({ id, kind, title, version, updated }) => ({ id, kind, title, version, updated })) };

/** Demo answers for this screen's page tools, keyed by the path after `/api`. */
export const GET: Record<string, unknown> = { "/spaces": LIBRARY };

function shelve(book: Book): void {
  const at = `/spaces/${encodeURIComponent(book.id)}`;
  GET[`${at}/view`] = { id: book.id, kind: book.kind, title: book.title, version: book.version, summary: book.summary, rows: book.rows };
  GET[`${at}/summary`] = { name: book.title, text: book.text || "还没有记录。", truncated: false };
  for (const r of book.rows) GET[`${at}/summary/${encodeURIComponent(r.id)}`] = { name: `${book.title} · ${r.title}`, text: r.text, truncated: false };
}
BOOKS.forEach(shelve);

/** Demo writes. Return undefined for a path this screen does not own. */
export function POST(path: string, body: unknown): unknown {
  if (path !== "/spaces") return undefined;
  const kind = (body as { kind?: unknown }).kind;
  const app = CATALOG.find((c) => c.id === kind);
  if (!app) throw new Rejected(422, { code: "invalid_request", message: "没有这款应用。" });
  const book: Book = { id: `demo-${LIBRARY.instances.length + 1}`, kind: app.id, title: app.title, version: 0, updated: Date.now() / 1000, summary: "还没有记录。", rows: [], text: "" };
  LIBRARY.instances.unshift({ id: book.id, kind: book.kind, title: book.title, version: 0, updated: book.updated });
  shelve(book);
  return LIBRARY.instances[0];
}
