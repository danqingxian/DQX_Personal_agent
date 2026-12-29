import { Rejected } from "../../api/errors";
import type { CardOption, Handoff, Method, Picked, Postcard, Recipe } from "../../api/pages";

// The task page's tools in the demo. The demo task is the Hangzhou trip in ../tasks.ts; its rows are
// repeated here because this file only sees row ids. Every name and figure is invented.

const ROWS: Record<string, { label: string; text: string; amount?: number; unit?: string }> = {
  h1: { label: "湖滨", text: "出门就是湖边，晚上散步方便。周末人多。", amount: 860, unit: "元/晚" },
  h2: { label: "灵隐", text: "安静，去寺里走路十分钟。离地铁远。", amount: 720, unit: "元/晚" },
  d1: { label: "第一天", text: "下午到，先在湖滨坐船，不走路。晚饭在酒店旁边。" },
  d2: { label: "第二天", text: "上午灵隐，包车到门口。下午回去歇着。" },
  d3: { label: "第三天", text: "茶村吃午饭，三点的车回家。" },
  t1: { label: "高铁票", text: "三张，靠过道" },
  t2: { label: "包车", text: "第二天上午，半天" },
  m1: { label: "", text: "您好，想订两间相邻的房间，老人膝盖不好，麻烦安排离电梯近的。" },
};
// In the demo the first day follows the hotel; the real page says so with `affects`.
const FIRST_DAY: Record<string, string> = { h1: ROWS.d1?.text ?? "", h2: "下午到，先去灵隐脚下的茶馆坐坐，不走路。晚饭在酒店吃。" };
const CODES: Record<string, string> = { h1: "a".repeat(24), h2: "b".repeat(24) };

const RECIPE: Recipe = {
  format: "dqx-method-1",
  name: "帮我选，也帮我往下排",
  instructions: "给出有取舍的备选，选一项就改好相关安排和草稿。\n按时间排好，写出衔接所需的间隔，留一手备选。\n拆成能一件件办完的事，保留已经勾过的。\n写好能直接使用的正文，没确认的地方用询问语气。",
  sections: ["choice", "timeline", "checklist", "draft"],
};

const METHOD: Method = {
  id: "demo-quotes",
  version: 2,
  project: "p0",
  title: "比报价先算总价",
  rule: "把单价、折扣、运费和加急费都算进总价，再看哪家赶得上日子。只列两家的差别，不复述报价单。",
  when: "报价，比价，供应商，印刷",
  except: "只问一家的时候",
  example: "两份印刷报价 · 第 2 版",
  active: true,
  at: Math.floor(Date.now() / 1000) - 86_400 * 9,
};

/** Demo answers for this screen's page tools, keyed by the path after `/api`. */
// Kept for the visit, so a method saved or stopped in the demo shows up on the shelf.
const SHELF: Method[] = [METHOD];

export const GET: Record<string, unknown> = { ...Object.fromEntries(Array.from({ length: 20 }, (_, i) => [`/pages/p${i + 1}/recipe`, RECIPE])), "/methods": SHELF };

/** Demo writes. Return undefined for a path this screen does not own. */
export function POST(path: string, body: unknown): unknown {
  const b = (body ?? {}) as Record<string, unknown>;
  if (path === "/methods/suggest") return /报价|比价|供应商|印/.test(String(b.goal)) ? [METHOD] : [];
  if (path === "/methods") return saveMethod(b);
  const tool = /^\/pages\/[^/]+\/(handoff|postcard|pick)$/.exec(path)?.[1];
  if (tool === "handoff") return handoff(b);
  if (tool === "postcard") return postcard(b);
  if (tool === "pick") return pick(String(b.text ?? ""));
  return undefined;
}

function saveMethod(b: Record<string, unknown>): Method {
  const text = (k: string) => (typeof b[k] === "string" ? (b[k] as string) : "");
  const prior = SHELF.find((m) => m.id === b.id);
  const at = Math.floor(Date.now() / 1000);
  const saved: Method =
    prior && b.active === false
      ? { ...prior, version: prior.version + 1, active: false, at }
      : { id: prior?.id ?? crypto.randomUUID(), version: (prior?.version ?? 0) + 1, project: text("project"), title: text("title"), rule: text("rule"), when: text("when"), except: text("except"), example: "带爸妈去杭州，三天 · 第 1 版", active: true, at };
  SHELF.splice(0, SHELF.length, saved, ...SHELF.filter((m) => m.id !== saved.id));
  return saved;
}

function base64(text: string): string {
  return btoa(Array.from(new TextEncoder().encode(text), (n) => String.fromCharCode(n)).join(""));
}

function handoff(b: Record<string, unknown>): Handoff {
  const format = b.format === "eml" || b.format === "xlsx" ? b.format : "ics";
  const title = String(b.title ?? "");
  const rows = (Array.isArray(b.rows) ? b.rows : []) as { label: string; text: string }[];
  const body = rows.map((r) => [r.label, r.text].filter(Boolean).join(format === "eml" ? "\n" : " · ")).join("\n\n");
  const stamp = (v: unknown) => String(v).replace(/[-:]/g, "") + "00";
  const file =
    format === "ics"
      ? ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//DQX//Demo//ZH", "BEGIN:VEVENT", "UID:demo@dqx", `DTSTART;TZID=${String(b.timezone)}:${stamp(b.start)}`, `DTEND;TZID=${String(b.timezone)}:${stamp(b.end)}`, `SUMMARY:${title}`, `DESCRIPTION:${body.replace(/\n/g, "\\n")}`, "END:VEVENT", "END:VCALENDAR", ""].join("\r\n")
      : format === "eml"
        ? `X-Unsent: 1\r\nSubject: ${title}\r\n${b.to ? `To: ${String(b.to)}\r\n` : ""}Content-Type: text/plain; charset=utf-8\r\n\r\n${body}\r\n`
        : `\ufeff标题,正文\r\n${rows.map((r) => `"${r.label}","${r.text}"`).join("\r\n")}\r\n`;
  return {
    format,
    filename: `DQX.${format}`,
    mime: format === "ics" ? "text/calendar" : format === "eml" ? "message/rfc822" : "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    notice: format === "xlsx" ? "演示版只排了预览，存下的文件是纯文字，不是真的表格。" : "演示版生成的文件，只用来看看样子。",
    base64: base64(file),
    preview: {
      title,
      rows,
      ...(format === "xlsx" ? {} : { body }),
      ...(format === "eml" ? { to: String(b.to ?? "") } : {}),
      ...(format === "ics" ? { start: String(b.start), end: String(b.end), timezone: String(b.timezone) } : {}),
    },
  };
}

function postcard(b: Record<string, unknown>): Postcard {
  const wanted = (Array.isArray(b.rows) ? b.rows : []) as string[];
  const lines = (choice: string) => wanted.map((id) => ({ label: ROWS[id]?.label ?? "", text: id === "d1" && choice ? (FIRST_DAY[choice] ?? "") : (ROWS[id]?.text ?? "") }));
  if (b.group !== "hotel") return { title: String(b.title), options: [{ label: "", text: "", tag: "", reply: "", lines: lines("") }] };
  const options = ["h1", "h2"].map((id, i): CardOption => {
    const row = ROWS[id] ?? { label: "", text: "" };
    return {
      label: row.label,
      text: b.showText ? row.text : "",
      tag: "",
      reply: `我选 ${"AB"[i]} · ${row.label} 〔dqx-${CODES[id]}〕`,
      lines: lines(id),
      ...(b.showAmount && row.amount !== undefined ? { amount: row.amount, unit: row.unit ?? "" } : {}),
    };
  });
  return { title: String(b.title), options };
}

function pick(text: string): Picked {
  const row = Object.keys(CODES).find((id) => text.includes(`dqx-${CODES[id]}`));
  if (!row) throw new Rejected(422, { code: "invalid_request", message: "请粘贴一个完整的选择，包含末尾的 dqx- 编号。" });
  const other = row === "h1" ? "h2" : "h1";
  return {
    row,
    label: ROWS[row]?.label ?? "",
    selected: false,
    changes: [{ id: "d1", title: "第一天", before: FIRST_DAY[other] ?? "", after: FIRST_DAY[row] ?? "", kind: "changed" }],
  };
}
