import { useEffect, useRef, useState } from "react";
import { Attach, type Attached } from "../components/Attach";
import { Face } from "../components/Face";
import { Icon } from "../components/Icon";
import type { Kind, Method, NewTask, NewTaskMore, Recipe, Task } from "../api/pages";
import { inApp } from "../host";
import { formatTime } from "../state/describe";
import type { Store } from "../state/store";
import { explain, linksIn, taskLine } from "../state/tasks";
import { useInstalledKits } from "./Helpers";
import { Page } from "./Page";
import type { Go } from "./Shell";
import { KIND_NAME } from "./TaskTools";
import "../styles/tasktools.css";

const DRAFT = "dqx.task.draft";

const CARRIED = "dqx.task.carried";

/**
 * Opens the new-task page with a goal and a piece of text already in it, so another screen
 * (an engineer's summary, a watch's readings) can become a task the owner still reviews first.
 */
export function carryToNewTask(go: Go, goal: string, name: string, text: string): void {
  // Words the owner typed and has not sent yet stay; the carried text still comes along.
  if (!sessionStorage.getItem(DRAFT)?.trim()) sessionStorage.setItem(DRAFT, goal);
  sessionStorage.setItem(CARRIED, JSON.stringify({ name, text }));
  go({ page: "new" });
}

export function takeCarried(): Attached[] {
  const raw = sessionStorage.getItem(CARRIED);
  sessionStorage.removeItem(CARRIED);
  try {
    const { name, text } = JSON.parse(raw ?? "null") as { name: string; text: string };
    return [{ key: `carried-${name}`, name, source: { type: "text", name, text } }];
  } catch {
    return [];
  }
}

/** Hand DQX a job whose result is a page to work on. */
export function NewTaskPage({ store, go, onMenu }: { store: Store; go: Go; onMenu: () => void }) {
  const [goal, setGoal] = useState(() => sessionStorage.getItem(DRAFT) ?? "");
  const [added, setAdded] = useState<Attached[]>(takeCarried);
  const [watch, setWatch] = useState(false);
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState("");
  const [method, setMethod] = useState<Method | null>(null);
  const [recipe, setRecipe] = useState<Recipe | null>(null);
  const kits = useInstalledKits(store);
  const [kitId, setKitId] = useState("");
  const kit = kits.data?.find((k) => k.id === kitId);
  const inGoal = linksIn(goal)
    .filter((l) => !added.some((a) => a.source.type === "url" && a.source.url === l.url))
    .map((source) => ({ key: source.url, name: source.url, source }));
  const materials = [...added, ...inGoal];
  const sources = materials.map((a) => a.source);
  const canWatch = sources.some((s) => s.type !== "text");
  const write = (text: string) => {
    setGoal(text);
    sessionStorage.setItem(DRAFT, text);
  };
  const start = async (form: HTMLFormElement) => {
    setSending(true);
    setProblem("");
    try {
      // Checkboxes follow material keys across edits. Only translate to positions at submit.
      const fields = new FormData(form);
      const task: NewTask & NewTaskMore = {
        goal: goal.trim(),
        sources,
        watch: watch && canWatch,
      };
      if (kit) {
        const { lead, helpers } = kit.team;
        const scope = Object.fromEntries(helpers.map((h) => [h, fields.getAll(h).map(Number)]));
        task.team = { mode: "page", lead, helpers, scope };
        task.recipe = kit.recipe;
      } else {
        if (method) task.method = { id: method.id, version: method.version };
        if (recipe) task.recipe = recipe;
      }
      const id = await store.tasks.create(task);
      sessionStorage.removeItem(DRAFT);
      go({ page: "task", id });
    } catch (error) {
      setProblem(explain(error));
      setSending(false);
    }
  };
  return (
    <Page store={store} label="新任务" onMenu={onMenu}>
      <header className="hello">
        <Face bot={null} size={72} />
        <div>
          <h1>要办什么？</h1>
        </div>
      </header>
      <form
        className="task-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (!sending) void start(e.currentTarget);
        }}
      >
        <textarea
          className="task-goal"
          aria-label="要办的事"
          rows={4}
          maxLength={5000}
          placeholder="把事情说清楚就行，条件和偏好也写上"
          value={goal}
          onChange={(e) => write(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && !e.nativeEvent.isComposing && goal.trim() && !sending) e.currentTarget.form?.requestSubmit();
          }}
        />
        {added.length > 0 && (
          <ul className="plain chips" aria-label="带上的资料">
            {added.map((a) => (
              <li key={a.key}>
                <span>{a.name}</span>
                <button type="button" onClick={() => setAdded(added.filter((x) => x !== a))} aria-label={`拿掉${a.name}`}>
                  <Icon name="x" size={14} />
                </button>
              </li>
            ))}
          </ul>
        )}
        <Attach store={store} disabled={sending || added.length >= 8} onAdd={(more) => setAdded((now) => [...now, ...more.filter((m) => !now.some((n) => n.key === m.key))].slice(0, 8))} />
        {kits.data && kits.data.length > 0 && (
          <label className="form-field">
            <span>请谁来做</span>
            <select value={kitId} disabled={sending} onChange={(e) => setKitId(e.target.value)}>
              <option value="">DQX</option>
              {kits.data.map((k) => <option key={k.id} value={k.id}>{k.title}</option>)}
            </select>
          </label>
        )}
        {kit ? (
          <div className="task-grants" key={kit.id}>
            <p>{kit.recipe.instructions}</p>
            <span className="sub">主笔「{kit.names[0]}」能读到全部资料。全队都会看到任务要求和小队做法，包括写在里面的链接。私密内容请单独加为资料。</span>
            {kit.team.helpers.map((h, i) => (
              <fieldset className="form-field" key={h} disabled={sending}>
                <legend>允许「{kit.names[i + 1]}」阅读</legend>
                <span className="sub">{materials.length ? "不勾选时，只讨论要求和做法，不读附件。" : "还没添加资料"}</span>
                {materials.map((a, position) => (
                  <label className="task-watch" key={a.key}>
                    <input type="checkbox" name={h} value={position} />
                    <span>{a.name}</span>
                  </label>
                ))}
              </fieldset>
            ))}
          </div>
        ) : (
          <>
            <MethodSuggest store={store} goal={goal} chosen={method} pick={setMethod} />
            <RecipePick recipe={recipe} pick={setRecipe} />
          </>
        )}
        {canWatch && (
          <label className="task-watch">
            <input type="checkbox" checked={watch} onChange={(e) => setWatch(e.target.checked)} />
            <span>
              资料有变化时，接着更新这一页
              {!inApp && sources.some((s) => s.type === "file") && <span className="sub">网页上传的文件不会自己更新。要跟着原文件走，用 Mac 客户端来选。</span>}
            </span>
          </label>
        )}
        {problem && (
          <p className="card-state bad" role="alert">
            {problem}
          </p>
        )}
        <div className="task-go">
          <button className="btn btn-primary btn-tall" disabled={!goal.trim() || sending}>
            {sending ? "正在交给 DQX…" : "交给 DQX"}
          </button>
        </div>
      </form>
      {!goal && added.length === 0 && (
        <Ideas
          go={go}
          use={(idea) => {
            write(idea.goal);
            setAdded(idea.materials.map((m) => ({ key: `idea-${idea.id}-${m.name}`, name: m.name, source: { type: "text", name: m.name, text: m.text } })));
          }}
        />
      )}
    </Page>
  );
}

export function TaskList({ tasks, go }: { tasks: Task[]; go: Go }) {
  return (
    <ul className="plain task-list">
      {tasks.map((t) => {
        const line = taskLine(t);
        return (
          <li key={t.id}>
            <button onClick={() => go({ page: "task", id: t.id })}>
              <span className="task-main">
                <strong>{t.title || t.goal}</strong>
                <span className={`sub tone-${line.tone}`}>{line.text}</span>
              </span>
              {t.watch && <span className="job-tag">跟着更新</span>}
              <time className="sub">{formatTime(t.updated)}</time>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

/** Offers a way of working the owner saved before, when the goal reads like that kind of job. Nothing is sent until they take it. */
function MethodSuggest({ store, goal, chosen, pick }: { store: Store; goal: string; chosen: Method | null; pick: (m: Method | null) => void }) {
  const q = goal.trim();
  const [found, setFound] = useState<Method[]>([]);
  const [skipped, setSkipped] = useState<string[]>([]);
  const [index, setIndex] = useState(0);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (q.length < 4 || chosen) return;
    let alive = true;
    const timer = setTimeout(() => {
      store.call<Method[]>("POST", "/methods/suggest", { goal: q }).then(
        (list) => {
          if (!alive) return;
          setFound(list);
          setIndex(0);
        },
        // A suggestion is a courtesy: when it cannot be had, the form works the same.
        () => alive && setFound([]),
      );
    }, 450);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [store, q, chosen]);

  if (chosen) {
    return (
      <div className="method-pick">
        <p className="tool-note">
          <span>
            这次带上做法「{chosen.title}」<span className="sub tool-inline"> 第 {chosen.version} 版</span>
          </span>
          <button type="button" className="btn btn-quiet" aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? "收起" : "看规则"}
          </button>
          <button type="button" className="icon-btn" aria-label="这次不带这个做法" onClick={() => pick(null)}>
            <Icon name="x" size={16} />
          </button>
        </p>
        {open && <MethodRule method={chosen} />}
        <p className="sub">DQX 只会收到这条做法的规则、适用的时候和例外。</p>
      </div>
    );
  }
  const list = q.length < 4 ? [] : found.filter((m) => m.active && !skipped.includes(m.id));
  const m = list[Math.min(index, list.length - 1)];
  if (!m) return null;
  return (
    <div className="method-pick" aria-live="polite">
      <p className="tool-note">
        <span>上次定下的做法「{m.title}」，这次也用吗？</span>
      </p>
      <div className="tool-also">
        <button type="button" className="btn btn-soft" onClick={() => pick(m)}>
          带上做法
        </button>
        <button type="button" className="btn btn-quiet" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? "收起" : "看规则"}
        </button>
        <button type="button" className="btn btn-quiet" onClick={() => setSkipped([...skipped, m.id])}>
          这次不用
        </button>
        {list.length > 1 && (
          <button type="button" className="btn btn-quiet" onClick={() => setIndex((index + 1) % list.length)}>
            换一条（共 {list.length} 条）
          </button>
        )}
      </div>
      {open && <MethodRule method={m} />}
    </div>
  );
}

function MethodRule({ method }: { method: Method }) {
  return (
    <dl className="tool-facts method-rule">
      <dt>怎么做</dt>
      <dd>{method.rule}</dd>
      <dt>哪些时候用</dt>
      <dd>{method.when}</dd>
      <dt>什么时候不用</dt>
      <dd>{method.except || "没写"}</dd>
      {method.example && (
        <>
          <dt>来自</dt>
          <dd>{method.example}</dd>
        </>
      )}
    </dl>
  );
}

/** Reads a way-of-working file as DQX wrote it: structure and words only, nothing else allowed in. */
export function readRecipe(raw: unknown): Recipe | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  if (r.format !== "dqx-method-1" || Object.keys(r).sort().join() !== "format,instructions,name,sections") return null;
  const { name, instructions, sections } = r;
  if (typeof name !== "string" || !name.trim() || [...name.trim()].length > 80) return null;
  if (typeof instructions !== "string" || [...instructions].length > 2400) return null;
  if (!Array.isArray(sections) || sections.length > 12 || !sections.every((k) => typeof k === "string" && k in KIND_NAME)) return null;
  return { format: "dqx-method-1", name: name.trim(), instructions, sections: sections as Kind[] };
}

function RecipePick({ recipe, pick }: { recipe: Recipe | null; pick: (r: Recipe | null) => void }) {
  const input = useRef<HTMLInputElement>(null);
  const [problem, setProblem] = useState("");
  const load = async (file: File | undefined) => {
    if (!file) return;
    setProblem("");
    try {
      const read = file.size <= 64 * 1024 ? readRecipe(JSON.parse(await file.text())) : null;
      if (read) pick(read);
      else setProblem("这不是 DQX 存的做法文件，或者里面多了别的东西。");
    } catch {
      setProblem("读不出这个文件，要 DQX 存的 .dqx.json。");
    }
  };
  if (recipe) {
    return (
      <div className="method-pick">
        <p className="tool-note">
          <span>
            照着做法文件「{recipe.name}」来<span className="sub tool-inline"> {recipe.sections.map((k) => KIND_NAME[k]).join("、")}</span>
          </span>
          <button type="button" className="icon-btn" aria-label="不用这个做法文件" onClick={() => pick(null)}>
            <Icon name="x" size={16} />
          </button>
        </p>
        {recipe.instructions && (
          <details className="more">
            <summary>怎么做</summary>
            <p className="sub">{recipe.instructions}</p>
          </details>
        )}
      </div>
    );
  }
  return (
    <div>
      <button type="button" className="link-btn method-file" onClick={() => input.current?.click()}>
        有做法文件？带上它
      </button>
      <input
        ref={input}
        type="file"
        hidden
        accept=".json,application/json"
        aria-label="选做法文件"
        onChange={(e) => {
          const file = e.target.files?.[0];
          e.target.value = "";
          void load(file);
        }}
      />
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
    </div>
  );
}

export interface Idea {
  id: string;
  title: string;
  line: string;
  goal: string;
  materials: { name: string; text: string }[];
  get: string[];
}

// Every name, shop and figure below is invented.
export const IDEAS: Idea[] = [
  {
    id: "quotes",
    title: "两份印刷报价，哪家划算",
    line: "单价、折扣、快递、交期都不一样",
    goal: "我要印 500 本小册子，下单后 6 个工作日内必须送到。按两份报价分别算总价，算上折扣、快递和加急，看哪家来得及，哪家更划算，最晚什么时候下单。",
    materials: [
      {
        name: "两份印刷报价.txt",
        text: [
          "【报价一 · 青石印务】",
          "A5 小册子 32 页，彩印骑马钉",
          "单价 4.20 元一本，满 400 本打 9 折",
          "快递 35 元一单，印好后 1 个工作日送到",
          "印制 3 个工作日",
          "报价 7 天内有效",
          "",
          "【报价二 · 小满快印】",
          "同样规格，单价 3.90 元一本，不打折",
          "快递每本 0.12 元，最多收 50 元",
          "印制 4 个工作日，加急 80 元可缩到 2 个工作日",
          "报价 3 天内有效",
        ].join("\n"),
      },
    ],
    get: ["两家的总价", "来不来得及", "最晚哪天下单"],
  },
  {
    id: "osaka",
    title: "大阪四天，先挑航班",
    line: "选一班，第一天和给酒店的信一起改",
    goal: "1 月下旬和阿澄去大阪四天。帮我从三班航班里挑一班，排好第一天，列出要问酒店的事，再写一封给酒店的英文咨询信，逐段附中文对照。花束是给她的惊喜，不要出现在她可能看到的部分。都还没订。",
    materials: [
      {
        name: "航班备选.txt",
        text: [
          "两人 · 上海浦东 → 大阪关西 · 1 月 23 日出发 · 1 月 27 日回",
          "",
          "A 早班  07:50 起飞 → 11:05 落地",
          "  要 05:20 起床，预计 13:00 到酒店",
          "  两人往返 4860 元",
          "",
          "B 午前  10:40 起飞 → 13:55 落地",
          "  要 08:00 起床，预计 15:50 到酒店",
          "  两人往返 4120 元",
          "",
          "C 下午  15:30 起飞 → 18:45 落地",
          "  要 09:30 起床，预计 20:40 到酒店",
          "  两人往返 3580 元",
          "",
          "都还没订。",
        ].join("\n"),
      },
      {
        name: "酒店和想问的事.md",
        text: [
          "酒店：中之岛河畔酒店，双床房，还没预订。",
          "",
          "想问酒店：",
          "- 能不能提前入住，或者先寄存行李",
          "- 晚上九点后到，房间会不会保留",
          "- 能不能代收一束花，放进房间",
          "",
          "花束是给阿澄的惊喜，只在给酒店的信里问，同行人看的行程里不要提。",
          "给酒店的信用英文写，每段下面附中文对照。",
        ].join("\n"),
      },
    ],
    get: ["挑一班，第一天跟着改", "要问酒店的事", "给酒店的英文信"],
  },
  {
    id: "upgrade",
    title: "这个库要不要升级",
    line: "对照更新说明和你的用法，列出要改的地方",
    goal: "看这份更新说明，对照我的用法，告诉我这次升不升、要改哪些地方，再列一张升级前的检查清单。",
    materials: [
      {
        name: "tidyhttp 3.0 更新说明.md",
        text: [
          "tidyhttp 3.0",
          "- 默认超时从不限时改成 30 秒",
          "- 去掉 Session.mount，改用 Session.adapter",
          "- 代理只读大写的 HTTPS_PROXY，不再读小写的 https_proxy",
          "- 修了重定向时丢 Cookie 的问题",
          "- 最低支持 Python 3.10",
        ].join("\n"),
      },
      {
        name: "我的用法.md",
        text: [
          "项目锁定 tidyhttp==2.8.1，跑在 Python 3.9 上。",
          "用 Session 复用连接，有两处用 Session.mount 挂了重试。",
          "代理写在 .env 里，用的是小写 https_proxy。",
          "上传大文件的接口一次要跑两分钟左右。",
          "升级前要跑 tests/test_api.py。",
        ].join("\n"),
      },
    ],
    get: ["升不升", "要改的地方", "升级前的检查清单"],
  },
  {
    id: "flat",
    title: "合租的电费网费怎么分",
    line: "有人只住了半个多月，有人先转了钱",
    goal: "我是阿宁。十一月的电费和网费按每人住的天数分摊，垫付的和已经转给我的都抵扣，单位元。做一张能勾选的结算单，再写一条发到合租群的通知。",
    materials: [
      {
        name: "十一月账单.csv",
        text: ["室友,住的天数,垫付电费,垫付网费,已转给阿宁", "阿宁,30,186.40,0,0", "小周,30,0,99,0", "老陈,18,0,0,50"].join("\n"),
      },
    ],
    get: ["能勾选的结算单", "一条群通知", "Excel 明细"],
  },
];

function Ideas({ go, use }: { go: Go; use: (idea: Idea) => void }) {
  const [shown, setShown] = useState<string | null>(null);
  const idea = IDEAS.find((i) => i.id === shown);
  return (
    <section className="ideas">
      <h2>找件事试试</h2>
      <ul className="plain examples">
        {IDEAS.map((i) => (
          <li key={i.id}>
            <button aria-expanded={shown === i.id} onClick={() => setShown(shown === i.id ? null : i.id)}>
              <strong>{i.title}</strong>
              <span className="sub">{i.line}</span>
            </button>
            {idea?.id === i.id && (
              <div className="idea">
                <p>{idea.goal}</p>
                {idea.materials.map((m) => (
                  <details key={m.name} className="more">
                    <summary>带上的材料：{m.name}</summary>
                    <pre className="field-pre">{m.text}</pre>
                  </details>
                ))}
                <p className="sub">会拿到：{idea.get.join("、")}</p>
                <div>
                  <button className="btn btn-soft" onClick={() => use(idea)}>
                    用这件
                  </button>
                </div>
              </div>
            )}
          </li>
        ))}
      </ul>
      <p className="sub ideas-more">
        也可以
        <button className="link-btn" onClick={() => go({ page: "watch" })}>
          盯一行字
        </button>
        <button className="link-btn" onClick={() => go({ page: "jobs" })}>
          交给工程师
        </button>
        <button className="link-btn" onClick={() => go({ page: "records" })}>
          从我的记录开始
        </button>
      </p>
    </section>
  );
}
