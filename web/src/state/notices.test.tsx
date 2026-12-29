import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { Item, Snapshot } from "../api/types";
import { NotificationCard } from "../components/Cards";
import { empty, reduce, type Action } from "./reducer";
import { superseded, unreacted } from "./selectors";
import { BLANK } from "./testing";

const item: Item = { id: "i1", session: "main", thread: "th", bot: "dqx", title: "交材料", status: "open", state: { stage: "等提交" }, revision: 1, created_at: 1, updated_at: 1 };
const snap: Snapshot = { ...BLANK, cursor: 10, messages: [], turns: [], interactions: [], tool_runs: [], refused: [], items: [item], notifications: [], timers: [], watches: [] };
const note = (id: string, summary: string, on: string | null = "i1") => ({ id, item: on, title: "交材料", summary, source: null, reaction: null });
let seq = 100;
const delivered = (data: Record<string, unknown>): Action => ({
  type: "event",
  event: { id: ++seq, session: "main", thread: "main", turn: null, type: "notify.delivered", at: 5, data },
});

describe("proactive messages about the same item", () => {
  it("puts the newest arrival first, by arrival not id, and flags the older one without voiding it", () => {
    // Arrival: "10" (12点前交), then "9" (16点半前交). Object key order alone would put "9" first.
    let s = reduce(empty, { type: "snapshot", snapshot: { ...snap, notifications: [note("10", "12点前交")] } });
    s = reduce(s, delivered(note("9", "16点半前交，原定中午作废")));
    s = reduce(s, delivered(note("n3", "别的事", null)));
    expect(unreacted(s).map((n) => n.id)).toEqual(["n3", "9", "10"]);
    expect([...superseded(s)]).toEqual(["10"]);
    s = reduce(s, delivered(note("10", "12点前交")));
    expect(unreacted(s).map((n) => n.id)).toEqual(["n3", "9", "10"]);

    const render = (id: string, newer: boolean) =>
      renderToStaticMarkup(
        <NotificationCard note={s.notifications[id]!} why={null} item={item} command={undefined} onReact={() => undefined} onOpen={() => undefined} newer={newer} />,
      );
    const old = render("10", true);
    expect(old).toContain("这件事还有更新的消息，请一起看");
    expect(old.indexOf("这件事还有更新的消息")).toBeLessThan(old.indexOf("12点前交"));
    expect(old).not.toContain("作废");
    expect(old).toContain("去看看");
    expect(old).toContain("有用");
    const latest = render("9", false);
    expect(latest).not.toContain("更新的消息");
    expect(latest).toContain("16点半前交，原定中午作废");
  });
});
