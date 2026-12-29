import { beforeAll, describe, expect, it } from "vitest";
import type { Backend } from "../api/client";
import { Rejected } from "../api/errors";
import type { Bot, Event, Interaction, SubmitReceipt } from "../api/types";
import { CAST, FACES, labelOf, learn, memberOf, personaOf, readPersona, toLabels, toNames, withRoster } from "../crew";
import { loadRecordings } from "../mock/backend";
import { parseRoute } from "../views/Shell";
import { empty, reduce, type State } from "./reducer";
import { chatRows, jobsOf, waitingElsewhere, type Job } from "./selectors";
import { Store } from "./store";

const team = loadRecordings().team!;

/** The state after the first event that matches. */
function until(match: (e: Event) => boolean): State {
  let state = reduce(empty, { type: "snapshot", snapshot: team.snapshot_start });
  for (const f of team.frames) {
    if (f.kind !== "event") continue;
    state = reduce(state, { type: "event", event: f.data as Event });
    if (match(f.data as Event)) return state;
  }
  throw new Error("no such event in the recording");
}
const handout = (state: State): Job[] => chatRows(state, "main").flatMap((r) => (r.kind === "handout" ? r.jobs : []));

describe("work handed to other bots, from a recording of the real backend", () => {
  it("shows each bot at work, and asks the owner nothing while DQX waits for them", () => {
    const state = until((e) => e.type === "turn.waiting");
    expect(handout(state).map((j) => [j.bot, j.state])).toEqual([["calendar", "doing"], ["research", "doing"], ["mail", "doing"]]);
    expect(waitingElsewhere(state, "")).toEqual([]);
    expect(chatRows(state, "main").some((r) => r.kind === "card")).toBe(false);
  });

  it("marks a bot done as soon as it answers, before DQX picks the answer up", () => {
    // The three work at once, so which answers first differs from one recording to the next.
    let first = "";
    const state = until((e) => e.type === "turn.succeeded" && e.thread !== "main" && Boolean((first = e.thread)));
    const bot = state.threads[first]?.bot;
    expect(bot).toBeTruthy();
    expect(handout(state).map((j) => [j.bot, j.state])).toContainEqual([bot, "done"]);
    expect(handout(state).filter((j) => j.state === "doing")).toHaveLength(2);
  });

  it("ends with every answer, without the server's wrapping, and the same on the bot's own page", () => {
    const state = until((e) => e.type === "turn.succeeded" && e.thread === "main");
    expect(handout(state).map((j) => j.answer)).toEqual(["周五下午 3 点到 5 点空着。", "上个月发了一篇，讲怎么共享数据。", "约时间的邮件写好了，定在下午 3 点。"]);
    expect(jobsOf(state, "calendar")).toMatchObject([{ task: "查周五下午哪段空着。", state: "done", answer: "周五下午 3 点到 5 点空着。" }]);
  });

  it("shows the same after a reload", () => {
    const state = reduce(empty, { type: "snapshot", snapshot: team.snapshot_end });
    expect(handout(state).map((j) => j.state)).toEqual(["done", "done", "done"]);
  });
});

const lead: Bot = { name: "dqx", persona: "You are DQX.", model: "m", tools: ["delegate", "recall", "mail_read"], memory: "dqx", hosts: [], harness: "dqx", computer: null, label: null, face: null };

function directory(fail = 0) {
  let bots = [lead];
  let left = fail;
  const backend = {
    bots: () => Promise.resolve({ bots, main: "dqx" }),
    createBot: (_: string, bot: Bot) => {
      if (left-- > 0) return Promise.reject(new Error("no"));
      if (bots.some((b) => b.name === bot.name)) return Promise.reject(new Error("exists"));
      bots = [...bots, bot];
      return Promise.resolve();
    },
    updateBot: (name: string, _: string, change: Partial<Bot>) => {
      bots = bots.map((b) => (b.name === name ? { ...b, ...change } : b));
      return Promise.resolve();
    },
  } as unknown as Backend;
  return { store: new Store(backend, () => undefined), bots: () => bots };
}

describe("adding bots", () => {
  it("creates them with no more tools than DQX has, and tells DQX about them", async () => {
    const { store, bots } = directory();
    await store.hire(["mail", "research"]);
    const mail = bots().find((b) => b.name === "mail");
    expect(mail?.tools).toEqual(["mail_read", "recall"]);
    const persona = bots()[0]?.persona ?? "";
    expect(persona.startsWith("You are DQX.")).toBe(true);
    expect(persona).toContain('delegate(to="mail") instead of mail_read.');
    expect(persona).not.toContain("calendar_list");
    expect(store.getState().bots).toHaveLength(3);
  });

  it("does only what is left when run again after a failure", async () => {
    const { store, bots } = directory(1);
    await expect(store.hire(["mail"])).rejects.toThrow();
    await store.hire(["mail"]);
    await store.hire(["mail"]);
    expect(bots().map((b) => b.name)).toEqual(["dqx", "mail"]);
    expect(bots()[0]?.persona.match(/You lead a team/g)).toHaveLength(1);
  });

  it("keeps what the owner wrote in the persona when the list changes", () => {
    const helper = (name: string) => ({ ...CAST.find((m) => m.name === name)! });
    const once = withRoster("Mine.", [helper("mail")]);
    expect(withRoster(once, [helper("mail"), helper("brief")]).startsWith("Mine.\n\n")).toBe(true);
    expect(withRoster(once, [])).toBe("Mine.");
  });

  it("uses names the server accepts", () => {
    for (const m of CAST) expect(m.name).toMatch(/^[a-z][a-z0-9-]{0,31}$/);
  });
});

describe("changing what a card asks for", () => {
  const ready = (submit: () => Promise<SubmitReceipt>) => {
    const said: string[] = [];
    const backend = {
      submit: (_s: string, _t: string, _r: string, text: string) => (said.push(text), submit()),
      respond: (_i: string, _r: string, answer: { decision: string }) => (said.push(answer.decision), new Promise(() => undefined)),
    } as unknown as Backend;
    const store = new Store(backend, () => undefined);
    store.dispatch({ type: "snapshot", snapshot: team.checkpoints.at(-1)! });
    const card = Object.values(store.getState().interactions).find((c) => c.kind === "approval") as Interaction;
    return { store, card, said };
  };

  it("sends what to change, then refuses the card, once however often it is pressed", async () => {
    const { store, card, said } = ready(() => Promise.resolve({ turn: team.checkpoints.at(-1)!.turns[0]!, converted: "steer" }));
    const first = store.revise(card, "改到下周一");
    void store.revise(card, "改到下周一");
    expect(said).toEqual(["改到下周一"]);
    expect(await first).toBe(true);
    expect(said).toEqual(["改到下周一", "deny"]);
  });

  it("leaves the card alone when the message does not get through", async () => {
    const { store, card, said } = ready(() => Promise.reject(new Rejected(400, { code: "invalid", message: "no" })));
    expect(await store.revise(card, "改到下周一")).toBe(false);
    expect(said).toEqual(["改到下周一"]);
  });
});

it("reads the page from the address, and falls back to the first page", () => {
  expect(parseRoute("")).toEqual({ page: "today" });
  expect(parseRoute("#/chat")).toEqual({ page: "chat" });
  expect(parseRoute("#/items/a%2Fb")).toEqual({ page: "item", id: "a/b" });
  expect(parseRoute("#/waiting")).toEqual({ page: "waiting" });
  expect(parseRoute("#/nowhere")).toEqual({ page: "today" });
});

describe("bots the owner makes", () => {
  const paper = { label: "论文 bot", job: "找论文，读完说重点", how: "先给结论" };

  it("reads its name and job back from the persona on any device, and puts it in DQX's list", async () => {
    const { store, bots } = directory();
    const name = store.newBotName();
    expect(name).toMatch(/^bot-[a-z0-9]{8}$/);
    await store.makeBot(name, { persona: personaOf(paper), model: "m", tools: ["recall", "mail_read"], hosts: [], face: null });
    expect(bots()[1]).toMatchObject({ name, memory: name });
    expect(readPersona(bots()[1]!.persona)).toEqual(paper);
    expect(labelOf(name)).toBe("论文 bot");
    expect(bots()[0]?.persona).toContain(`找论文，读完说重点: delegate(to="${name}") instead of mail_read.`);
    expect(bots()[0]?.persona).toContain("these bots are called 论文 bot");
  });

  it("finishes the same bot when pressed again after a failure", async () => {
    const { store, bots } = directory(1);
    const made = { persona: personaOf(paper), model: "m", tools: [], hosts: [], face: null };
    await expect(store.makeBot("bot-1", made)).rejects.toThrow();
    await store.makeBot("bot-1", made);
    await store.makeBot("bot-1", { ...made, model: "n" });
    expect(bots().map((b) => [b.name, b.model])).toEqual([["dqx", "m"], ["bot-1", "n"]]);
  });

  it("leaves a tool to the cast when both hold it", () => {
    const own = { name: "bot-1", persona: personaOf(paper), tools: ["mail_read", "fetch_url"] };
    const mail = CAST.find((m) => m.name === "mail")!;
    const text = withRoster("Mine.", [own, mail]);
    expect(text).toContain('delegate(to="bot-1") instead of fetch_url.');
    expect(text.match(/mail_read/g)).toHaveLength(1);
  });
});

describe("names in the group", () => {
  beforeAll(() => learn([{ name: "bot-1", persona: personaOf({ label: "资料", job: "x", how: "" }), model: "m", tools: [], memory: "bot-1", hosts: [], harness: "dqx", computer: null, label: null, face: null }]));
  const names = ["dqx", "calendar", "research", "bot-1"];

  it("turns what the owner sees into what the server reads, and back", () => {
    const sent = toNames("@日程 bot 看周五，@资料 bot找论文，@资料 记一下 @DQX", names);
    expect(sent).toBe("@calendar 看周五，@research 找论文，@bot-1 记一下 @dqx");
    expect(toLabels(sent, names)).toBe("@日程 bot 看周五，@资料 bot 找论文，@资料 记一下 @DQX");
  });

  it("leaves addresses and longer words alone", () => {
    expect(toNames("写给 a@dqx 和 @budget", names)).toBe("写给 a@dqx 和 @budget");
    expect(toLabels("a@dqx @nobody", names)).toBe("a@dqx @nobody");
  });
});

describe("how a bot looks", () => {
  const bot = (name: string, persona: string, face: string | null = null): Bot => ({ name, persona, model: "m", tools: [], memory: name, hosts: [], harness: "dqx", computer: null, label: null, face });

  it("wears the portrait it was given, and its own otherwise", () => {
    learn([bot("bot-a", personaOf({ label: "论文 bot", job: "找论文", how: "" }), "mail"), bot("research", "x", null), bot("bot-b", personaOf({ label: "旅行 bot", job: "排行程", how: "" }))]);
    expect(memberOf("bot-a").face).toBe(FACES.mail);
    expect(memberOf("research").face).toBe(FACES.research);
    expect(memberOf("bot-b").face).toBeNull();
    // A key this page does not know is drawn as if none were set.
    learn([bot("research", "x", "unknown")]);
    expect(memberOf("research").face).toBe(FACES.research);
  });

  it("does not show DQX's house rules as what the owner wrote", () => {
    expect(readPersona(personaOf({ label: "论文 bot", job: "找论文", how: "" }))?.how).toBe("");
    expect(readPersona(personaOf({ label: "论文 bot", job: "找论文", how: "先给结论" }))?.how).toBe("先给结论");
  });
});
