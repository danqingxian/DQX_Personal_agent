import { Rejected } from "../api/errors";
import type { Edition, NewTask, Section, Source, StoredFile, Task, TaskAction, TaskMore } from "../api/pages";

const row = (id: string, label: string, text: string, more: object = {}) => ({ id, label, text, tag: "", refs: [], selected: false, done: false, locked: false, ...more });

const sections = (source: string | undefined): Section[] => [
  {
    id: "hotel",
    kind: "choice",
    title: "住哪儿",
    rows: [
      row("h1", "湖滨", "出门就是湖边，晚上散步方便。周末人多。", { amount: 860, unit: "元/晚", selected: true, ...(source ? { refs: [{ source, quote: "湖滨 大床房 860 元/晚，含早" }] } : {}) }),
      row("h2", "灵隐", "安静，去寺里走路十分钟。离地铁远。", { amount: 720, unit: "元/晚" }),
    ],
  },
  {
    id: "days",
    kind: "timeline",
    title: "三天怎么走",
    rows: [
      row("d1", "第一天", "下午到，先在湖滨坐船，不走路。晚饭在酒店旁边。"),
      row("d2", "第二天", "上午灵隐，包车到门口。下午回去歇着。"),
      row("d3", "第三天", "茶村吃午饭，三点的车回家。"),
    ],
  },
  {
    id: "todo",
    kind: "checklist",
    title: "要订的",
    rows: [row("t1", "高铁票", "三张，靠过道"), row("t2", "包车", "第二天上午，半天")],
  },
  { id: "mail", kind: "draft", title: "给酒店的信", attention: ["入住日期还没确认，发之前补上"], rows: [row("m1", "", "您好，想订两间相邻的房间，老人膝盖不好，麻烦安排离电梯近的。")] },
];

/** A small server for tasks: it keeps revisions and versions, so the page's own rules can be tried without a model. */
export class MockTasks {
  private list: Task[] = [];
  private past = new Map<string, (Edition & { saved: Task })[]>();
  private files = new Map<string, StoredFile>();
  private cursor = 1;
  private readonly seen = new Map<string, string>();

  constructor(private readonly changed: () => void) {}

  /** Pages that already exist, such as a team page with a routine, for a demo of 定时任务. */
  seed(pages: Task[]): void {
    this.list = [...pages, ...this.list.filter((t) => !pages.some((p) => p.id === t.id))];
    this.touch();
  }

  read(): { pages: Task[]; cursor: number } {
    return structuredClone({ pages: this.list, cursor: this.cursor });
  }

  create(request: string, { goal, sources, watch }: NewTask): { id: string } {
    const known = this.seen.get(request);
    if (known) return { id: known };
    const id = `p${this.list.length + 1}`;
    this.seen.set(request, id);
    const now = Date.now() / 1000;
    const task: Task = {
      id, goal, watch, revision: 1, edition: 0, title: "", summary: "", sections: [], changes: [], headline: "", status: "reading", error: "",
      archived: false, unread: false, updated: now, checked: null,
      // Like the server: a file is only named, its text stays behind.
      sources: sources.map((s, i): Source =>
        s.type === "file"
          ? { id: `s${i}`, type: "file", name: this.files.get(s.ref)?.name ?? "文件", ref: s.ref }
          : { id: `s${i}`, type: s.type, name: s.type === "url" ? s.url : s.name, url: s.type === "url" ? s.url : "", text: s.type === "text" ? s.text : "湖滨 大床房 860 元/晚，含早", truncated: false },
      ),
    };
    this.list = [task, ...this.list];
    this.touch();
    setTimeout(() => this.write(id, { status: "writing" }), 400);
    setTimeout(() => {
      this.write(id, { status: "ready", edition: 1, title: "带爸妈去杭州，三天", summary: "每天只去一个地方，走路都在半小时以内。", sections: sections(task.sources[0]?.id), headline: "第一版好了", checked: now, unread: true });
    }, 1_000);
    return { id };
  }

  change(id: string, request: string, revision: number, action: TaskAction): void {
    if (this.seen.has(request)) return;
    const task = this.list.find((t) => t.id === id);
    if (!task) throw new Rejected(404, { code: "not_found", message: "找不到这件任务。" });
    if (action.action === "seen") return this.write(id, { unread: false }, false);
    if (revision !== task.revision) throw new Rejected(409, { code: "item_conflict", message: "这一页已经有更新。" });
    this.seen.set(request, id);
    const rows = (fn: (r: Section["rows"][number], s: Section) => Section["rows"][number] | null) =>
      task.sections.map((s) => ({ ...s, rows: s.rows.flatMap((r) => fn(r, s) ?? []) })).filter((s) => s.rows.length > 0);
    switch (action.action) {
      case "choose":
        return this.write(id, { sections: rows((r, s) => (s.rows.some((x) => x.id === action.row) ? { ...r, selected: r.id === action.row } : r)) });
      case "toggle":
        return this.write(id, { sections: rows((r) => (r.id === action.row ? { ...r, done: !r.done } : r)) });
      case "edit":
        return this.write(id, { sections: rows((r) => (r.id === action.row ? { ...r, label: action.label, text: action.text, locked: true } : r)) });
      case "unlock":
        return this.write(id, { sections: rows((r) => (r.id === action.row ? { ...r, locked: false } : r)) });
      case "remove":
        return this.write(id, { sections: rows((r) => (r.id === action.row ? null : r)) });
      case "add":
        return this.write(id, { sections: task.sections.map((s) => (s.id === action.section ? { ...s, rows: [...s.rows, row(`my${task.revision}`, action.label, action.text, { locked: true })] } : s)) });
      case "archive":
      case "reopen":
        return this.write(id, { archived: action.action === "archive" });
      case "watch":
        return this.write(id, { watch: action.enabled });
      case "routine": {
        const team = (task as Task & TaskMore).team;
        if (!team?.routine) return this.write(id, {});
        return this.write(id, { team: { ...team, routine: { ...team.routine, enabled: action.enabled } } } as Partial<Task>);
      }
      case "restore": {
        const saved = this.past.get(id)?.find((e) => e.revision === action.target)?.saved;
        if (!saved) throw new Rejected(404, { code: "not_found", message: "找不到这一版。" });
        return this.write(id, { sections: saved.sections, title: saved.title, edition: task.edition + 1, headline: "回到以前的一版" });
      }
      case "refine": {
        this.write(id, { status: "writing" });
        setTimeout(() => {
          const now = this.list.find((t) => t.id === id);
          if (!now) return;
          const after = "上午灵隐，包车到门口。下午去茶馆坐坐。";
          const next = now.sections.map((s) => ({ ...s, rows: s.rows.map((r) => (r.id === "d2" && !r.locked ? { ...r, text: after } : r)) }));
          this.write(id, { status: "ready", edition: now.edition + 1, sections: next, headline: "第二天下午换成茶馆", unread: true, changes: [{ id: "d2", title: "第二天", before: "下午回去歇着。", after, kind: "changed" }] });
        }, 600);
        return;
      }
      default:
        return this.write(id, {});
    }
  }

  history(id: string): Edition[] {
    return (this.past.get(id) ?? []).map(({ revision, edition, at, headline }) => ({ revision, edition, at, headline })).reverse();
  }

  upload(name: string): StoredFile {
    const file = { ref: `f${this.files.size + 1}`, name, digest: "1", updated_at: Date.now() / 1000, watched: false };
    this.files.set(file.ref, file);
    return file;
  }

  private write(id: string, change: Partial<Task>, counts = true): void {
    this.list = this.list.map((t) => {
      if (t.id !== id) return t;
      const next = { ...t, ...change, revision: t.revision + (counts ? 1 : 0), updated: Date.now() / 1000 };
      if (change.edition) this.past.set(id, [...(this.past.get(id) ?? []), { revision: next.revision, edition: next.edition, at: next.updated, headline: next.headline, saved: structuredClone(next) }]);
      return next;
    });
    this.touch();
  }

  private touch(): void {
    this.cursor++;
    this.changed();
  }
}
