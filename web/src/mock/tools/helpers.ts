import { Rejected } from "../../api/errors";

// Demo answers for 我的助手: templates, team files and 做法. The shapes follow
// dqx/app/pages/templates.py, kit.py and methods.py. Every name and example is invented.

const DAY = 86_400;
const now = () => Date.now() / 1000;
const refused = (message: string) => new Rejected(422, { code: "invalid_request", message });

const routine = (key: string, name: string, prompt: string, schedule: Record<string, unknown>, description: string, reason = "") => ({
  key, name, prompt, timeZone: "Asia/Shanghai", schedule, requestedEnabled: false, enabled: false, supported: !reason, reason, description,
});

const TEMPLATES = [
  {
    id: "personal-assistant",
    version: "1.2.0",
    name: "Nova",
    summary: "把你选的日程、待回邮件和截止日期整理成一屏晨报，周日一起计划下周。",
    examples: ["按我选的日历整理明天出门前要准备的东西。", "看这封续约通知，帮我列出要确认的费用，再起草回复。"],
    instructions: "你是主人的私人助理。每天早上先看今天的日程，再看等回复的邮件，最后提醒快到期的事。\n写得短，先说结论。拿不准的日期和金额照原文写，并说明出处。",
  },
  {
    id: "nova-cheeky",
    version: "1.4.0",
    name: "Nova (cheeky)",
    summary: "说话更俏皮的 Nova。和你一起排计划、挑选项、把难开口的信写好。",
    examples: ["周末只有半天空档，帮我选个不赶时间的去处。", "这两份报价里，哪几项值得再问一句？"],
    instructions: "你说话轻松一点，可以开个小玩笑，但事情要说准。\n帮主人挑选项时最多给三个，每个写一句为什么。难开口的信先给一版温和的。",
  },
];

const SCHEDULES = [
  routine("morning", "Morning brief", "整理今天的日程、待回邮件和快到期的事，写成一屏晨报。", { kind: "cron", expression: "0 8 * * *" }, "每天 08:00 · Asia/Shanghai"),
  routine("new-mail", "New email", "有新邮件时看要不要回。", { kind: "event", event: "gmail.new_message" }, "Gmail 收到新邮件时", "尚未接入此账户事件，不能自动触发。"),
  routine("weekly", "Weekly plan", "回顾这一周，列出下周要做的三件事。", { kind: "cron", expression: "0 18 * * 0" }, "每周日 18:00 · Asia/Shanghai"),
];

const KIT_WARNINGS = [
  "只传公开文字、分工、资料类型和页面结构。请逐字核对手写内容，删掉私人信息。",
  "安装不会连接账户、选择材料、调用模型或开启作息。需要的资料由接收者自己选。",
];

const kits: unknown[] = [
  {
    id: "c1f0a7d2e9b84c3a",
    title: "周末出行小队",
    names: ["行程主笔", "天气搭档"],
    needs: ["calendar", "weather"],
    team: { mode: "page", lead: "member-3f9a1c0d2b7e", helpers: ["member-8b2e47a6c1d3"] },
    recipe: {
      format: "dqx-method-1",
      name: "周末出行小队",
      instructions: "先列两三个去处，每个写清路上多久、要不要排队。天气不好就换室内的。",
      sections: ["choice", "timeline", "checklist"],
    },
  },
];

const methods: Method[] = [
  {
    id: "7d1e2c9a4b6f4e0a",
    version: 2,
    project: "demo-trip",
    title: "带老人出门先看电梯",
    rule: "带爸妈出门，车站优先选有电梯的出口，一天最多换乘一次，宁可多走一段平路。",
    when: "带老人出行、全家旅行",
    except: "独自出差",
    example: "带爸妈去杭州，三天 · 第 2 版",
    active: true,
    at: now() - 2 * DAY,
  },
  {
    id: "2a9c4e1b7d3f4a8c",
    version: 1,
    project: "demo-quotes",
    title: "报价先比总价",
    rule: "比较报价时先算含税总价，再列出各家没写清的条件，不只看单价。",
    when: "比价，报价，续约",
    except: "",
    example: "两家搬家公司的报价 · 第 1 版",
    active: true,
    at: now() - 6 * DAY,
  },
  {
    id: "5f3b8d2c6e1a4f9b",
    version: 3,
    project: "demo-weekly",
    title: "周报只写做完的",
    rule: "周报只列这周做完的事，没做完的放到下周计划里，不写“进行中”。",
    when: "周报",
    except: "",
    example: "第 12 周周报 · 第 3 版",
    active: false,
    at: now() - 20 * DAY,
  },
];

interface Method {
  id: string;
  version: number;
  project: string;
  title: string;
  rule: string;
  when: string;
  except: string;
  example: string;
  active: boolean;
  at: number;
}

export const GET: Record<string, unknown> = {
  "/templates": { templates: TEMPLATES.map(({ id, version, name, summary, examples }) => ({ id, version, name, summary, examples })) },
  "/kits": kits,
  "/methods": methods,
};

const offers = new Map<string, unknown>();
const installed = new Set<string>();
let serial = 0;
const token = () => `demo-${++serial}`;
const member = () => `member-${Math.random().toString(16).slice(2, 14).padEnd(12, "0")}`;

function templateOffer(id: unknown) {
  const t = TEMPLATES.find((x) => x.id === id);
  if (!t) throw refused("找不到这个内置模板。");
  const offer = {
    preview: token(),
    source: `https://github.com/nuphos/bot-templates/blob/a93ba57/templates/${t.id}/manifest.json`,
    revision: "a93ba5783df823502a19aaf7ff5600ef3bdf51fc",
    warnings: ["应用需求只供核对，导入不会连接任何账户。", "日程默认关闭。请逐条确认周期和时区，账户事件仅供查看。"],
    bots: [
      {
        id: member(),
        name: t.name,
        summary: t.summary,
        instructions: t.instructions,
        origin: "Nuphos Templates",
        version: t.version,
        template: `${t.id}@${t.version}`,
        requirements: ["gmail", "google-calendar", "google-drive"],
        routines: SCHEDULES,
      },
    ],
  };
  offers.set(offer.preview, offer);
  return offer;
}

interface Kit {
  format: string;
  title: string;
  rule: string;
  roles: { name: string; task: string }[];
  needs: string[];
  sections: string[];
  routine?: unknown;
}

function readKit(body: Record<string, unknown>): Kit {
  let kit: unknown = body.kit;
  if (typeof body.payload === "string") {
    try {
      kit = JSON.parse(body.payload);
    } catch {
      throw refused("无法读取工作包，请检查 UTF-8 JSON。");
    }
  }
  const k = kit as Partial<Kit> | null;
  if (!k || k.format !== "dqx-kit-1") throw refused("请选择 DQX 的团队工作包。");
  if (!k.title?.trim() || !k.rule?.trim() || !Array.isArray(k.roles) || k.roles.length < 1 || k.roles.length > 3) {
    throw refused("工作包字段不完整，或带有不允许的额外内容。");
  }
  if (!Array.isArray(k.sections) || k.sections.length < 1 || !Array.isArray(k.needs)) throw refused("工作包的资料类型或页面模块无效，请检查数量、类型和重复项。");
  return k as Kit;
}

function kitOffer(body: Record<string, unknown>) {
  const kit = readKit(body);
  const roles = kit.roles.map((r, i) => ({
    name: r.name,
    instructions: `团队做法「${kit.title}」\n${kit.rule}\n本次分工：${r.task}${i === 0 ? kit.roles.slice(1).map((h) => `\n协作者 ${h.name}：${h.task}`).join("") : ""}`,
    routines: [],
  }));
  const key = JSON.stringify(kit);
  const offer = {
    preview: token(),
    kit,
    roles,
    recipe: { format: "dqx-method-1", name: kit.title, instructions: kit.rule, sections: kit.sections },
    warnings: KIT_WARNINGS,
    installed: installed.has(key),
  };
  offers.set(offer.preview, offer);
  return offer;
}

function offerOf(body: Record<string, unknown>): Record<string, unknown> {
  const offer = offers.get(String(body.preview));
  if (!offer) throw refused("预览已失效，请重新核对工作包后再确认。");
  return offer as Record<string, unknown>;
}

function saveMethod(body: Record<string, unknown>): Method {
  const prior = typeof body.id === "string" ? methods.find((m) => m.id === body.id) : undefined;
  if (body.id !== undefined) {
    if (!prior) throw refused("找不到这条做法。");
    if (!prior.active) throw refused("这条做法已停用。");
    if (prior.version !== body.version) throw refused("这条做法已经修改，请看过新版再确认。");
  }
  const saved: Method =
    prior && body.active === false
      ? { ...prior, version: prior.version + 1, active: false, at: now() }
      : {
          id: prior?.id ?? Math.random().toString(16).slice(2, 18),
          version: (prior?.version ?? 0) + 1,
          project: String(body.project),
          title: String(body.title ?? ""),
          rule: String(body.rule ?? ""),
          when: String(body.when ?? ""),
          except: String(body.except ?? ""),
          example: "演示里的任务 · 第 1 版",
          active: true,
          at: now(),
        };
  const at = methods.findIndex((m) => m.id === saved.id);
  if (at >= 0) methods.splice(at, 1);
  methods.unshift(saved);
  return saved;
}

/** Demo writes. Return undefined for a path this screen does not own. */
export function POST(path: string, raw: unknown): unknown {
  const body = (raw ?? {}) as Record<string, unknown>;
  switch (path) {
    case "/templates/preview":
      if (typeof body.payload === "string") throw refused("演示版读不了模板文件，先看看自带的两个。");
      return templateOffer(body.id);
    case "/templates/install": {
      const offer = offerOf(body) as { bots: { id: string; name: string; summary: string; instructions: string; routines: unknown[] }[] };
      offers.delete(String(body.preview));
      return offer.bots.map((b) => ({
        name: b.id,
        persona: `Your name is 「${b.name}」. Your job: ${b.summary}\n\n${b.instructions}`,
        model: "deepseek-flash",
        memory: b.id,
        tools: [],
        hosts: [],
        routines: b.routines,
      }));
    }
    case "/kits/draft":
      return {
        kit: {
          format: "dqx-kit-1",
          title: "替我跟进这件事",
          rule: "先列出能选的几样，写清各自的代价。\n把要做的事排成清单，到点提醒。",
          roles: [{ name: "主笔", task: "整合本次资料和同伴意见，把可直接用的结果写成一页。" }],
          needs: ["document", "page"],
          sections: ["choice", "checklist", "note"],
        },
        warnings: [...KIT_WARNINGS, "私有助手使用通用分工。请手写愿意公开的名字、做法和职责。"],
        optionalRoutine: { kind: "cron", expression: "0 9 * * 1" },
      };
    case "/kits/preview":
      return kitOffer(body);
    case "/kits/export":
      return structuredClone((offerOf(body) as { kit: Kit }).kit);
    case "/kits/install": {
      const offer = offerOf(body) as { kit: Kit; recipe: unknown };
      const key = JSON.stringify(offer.kit);
      const ids = offer.kit.roles.map(() => member());
      const done = {
        id: Math.random().toString(16).slice(2, 18),
        title: offer.kit.title,
        names: offer.kit.roles.map((r) => r.name),
        needs: offer.kit.needs,
        team: { mode: "page", lead: ids[0], helpers: ids.slice(1) },
        recipe: offer.recipe,
      };
      if (!installed.has(key)) kits.unshift(done);
      installed.add(key);
      return done;
    }
    case "/methods":
      return saveMethod(body);
  }
  return undefined;
}
