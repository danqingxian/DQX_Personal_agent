import { describe, expect, it } from "vitest";
import type { Postcard, Task } from "../api/pages";
import type { Method } from "../api/pages";
import { cardHtml, cardSpots, cents, cleanCard, daysLabel, findWords, habitLine, methodProblem, safeName, secretWords, shelfOrder, toolsFor } from "./TaskTools";

const card: Postcard = {
  title: "帮我挑一个",
  options: [
    { label: "湖滨", text: "", tag: "", reply: "我选 A · 湖滨 〔dqx-aaaaaaaaaaaaaaaaaaaaaaaa〕", lines: [{ label: "第一天", text: "坐船" }], amount: 860, unit: "元/晚" },
    { label: "灵隐", text: "", tag: "", reply: "我选 B · 灵隐 〔dqx-bbbbbbbbbbbbbbbbbbbbbbbb〕", lines: [{ label: "第一天", text: "喝茶" }] },
  ],
};

describe("words the owner keeps to themself", () => {
  it("splits on spaces and Chinese punctuation and keeps a repeat once", () => {
    expect(secretWords(" 生日，花束、惊喜 生日  ＳＵＲＰＲＩＳＥ surprise")).toEqual(["生日", "花束", "惊喜", "ＳＵＲＰＲＩＳＥ"]);
    expect(secretWords("  ，、 ")).toEqual([]);
  });

  it("finds a word across width, case and hidden marks, and says where", () => {
    const spots = [
      { where: "标题", text: "给阿澄的 Sur​prise" },
      { where: "第 1 行", text: "订一束花" },
    ];
    expect(findWords(spots, ["ｓｕｒｐｒｉｓｅ", "花", "生日"])).toEqual([
      { where: "标题", word: "ｓｕｒｐｒｉｓｅ" },
      { where: "第 1 行", word: "花" },
    ]);
  });

  it("searches every option of a card, not only the one shown first", () => {
    const where = findWords(cardSpots(card), ["喝茶", "860"]).map((f) => f.where);
    expect(where).toEqual(["A 选项的金额", "B 选项的第 1 行"]);
  });
});

describe("the file a recipient opens", () => {
  it("keeps the data inert even when it holds markup", () => {
    const html = cardHtml({ ...card, title: "</script><script>alert(1)</script>& " });
    expect(html.match(/<script/g)).toHaveLength(2);
    const data = /<script type="application\/json" id="data">(.*)<\/script>/.exec(html)?.[1] ?? "";
    expect(JSON.parse(data).title).toBe("</script><script>alert(1)</script>& ");
    expect(html).toContain("default-src 'none'");
  });

  it("drops whatever a recipient does not need", () => {
    const extra = { ...card, owner: "x", options: [{ ...card.options[1]!, row: "h2", amount: Number.NaN }] } as unknown as Postcard;
    expect(cleanCard(extra)).toEqual({ title: "帮我挑一个", options: [{ label: "灵隐", text: "", tag: "", reply: card.options[1]!.reply, lines: [{ label: "第一天", text: "喝茶" }] }] });
  });

  it("names a plain note's lines without option letters", () => {
    const plain: Postcard = { title: "给你的一页", options: [{ label: "", text: "", tag: "", reply: "", lines: [{ label: "", text: "三点的车" }] }] };
    expect(cardSpots(plain)).toEqual([
      { where: "标题", text: "给你的一页" },
      { where: "第 1 行", text: "三点的车" },
    ]);
  });
});

describe("small wordings", () => {
  it("writes cents as the original table does", () => {
    expect([cents(7200), cents(2750), cents(-1500), cents(5)]).toEqual(["72", "27.50", "-15", "0.05"]);
  });

  it("joins a habit into one line of at most 70 characters", () => {
    expect(habitLine(" 早上 拉伸 ", "十分钟\n不看手机")).toBe("早上 拉伸 · 十分钟 不看手机");
    expect(habitLine("走", null)).toBe("走");
    expect([...habitLine("长".repeat(80), "")].length).toBe(70);
  });

  it("names a schedule the way the server does", () => {
    expect(daysLabel([0, 1, 2, 3, 4, 5, 6])).toBe("每天");
    expect(daysLabel([5, 1, 2, 3, 4])).toBe("工作日");
    expect(daysLabel([3, 1])).toBe("每周一、三");
    expect(daysLabel([0])).toBe("每周日");
  });

  it("asks for the method's fields in order and within the server's limits", () => {
    const ok = { title: "比报价先算总价", rule: "算总价", when: "报价，比价", except: "" };
    expect(methodProblem(ok)).toBe("");
    expect(methodProblem({ ...ok, when: " " })).toMatch(/哪些时候用/);
    expect(methodProblem({ ...ok, rule: "长".repeat(601) })).toMatch(/最多 600 字/);
  });

  it("puts methods in use first, then the newest", () => {
    const m = (id: string, active: boolean, at: number) => ({ id, active, at }) as Method;
    expect(shelfOrder([m("old", true, 1), m("off", false, 9), m("new", true, 5)]).map((x) => x.id)).toEqual(["new", "old", "off"]);
  });

  it("makes a file name without path characters", () => {
    expect(safeName(" 帮我选/也帮我排: 第 2 版 ")).toBe("帮我选-也帮我排-第-2-版");
    expect(safeName("///")).toBe("做法");
  });
});

describe("what the 更多 menu offers", () => {
  const base = { id: "p1", sections: [], sources: [] } as unknown as Task;
  it("offers only the tools this page can use", () => {
    expect(toolsFor(base)).toEqual(["file", "card", "method"]);
    const rich = { ...base, split: { rows: [] }, sections: [{ kind: "choice" }], sources: [{ type: "space" }] } as unknown as Task;
    expect(toolsFor(rich)).toEqual(["split", "file", "card", "pick", "book", "method"]);
  });
});
