import { Rejected } from "../../api/errors";
import type { Catalog, Detail, Runner, Version } from "../../views/Engineering";

// 交给工程师 in the demo: Codex is installed, DeepSeek Harness is not. Three jobs, one at each
// decision: waiting for the owner's go-ahead, a version to check, and a version already taken.

const NAMES: Record<Runner, string> = { codex: "Codex", dsh: "DeepSeek Harness" };
const RUNNERS: Catalog["runners"] = [
  { id: "codex", name: "Codex", available: true, hint: "已找到命令行工具，执行时核对登录。" },
  { id: "dsh", name: "DeepSeek Harness", available: false, hint: "请在本机安装官方 @deepseek-ai/dsh 0.3.0-rc.2。" },
];
const EXAMPLE_FILES = ["README.md", "clockwork.py", "test_clockwork.py"];
const EMPTY_ZIP = "UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==";

const now = () => Math.floor(Date.now() / 1000);
const ago = (minutes: number) => now() - minutes * 60;

const CLOCK_FIX = `--- a/clockwork.py
+++ b/clockwork.py
@@ -1,3 +1,4 @@
 def shift_time(start: str, minutes: list[int]) -> str:
-    value = int(start.replace(":", "")) + sum(minutes)
-    return f"{value // 100:02d}:{value % 100:02d}"
+    hours, mins = map(int, start.split(":"))
+    total = (hours * 60 + mins + sum(minutes)) % (24 * 60)
+    return f"{total // 60:02d}:{total % 60:02d}"`;
const CLOCK_PASS = `....
----------------------------------------------------------------------
Ran 4 tests in 0.001s

OK`;

const clock: Detail = {
  id: "5c1e9a7f3b2d4e8a9f0c6b1d2e7a4c93",
  name: "时钟加分钟",
  runner: "codex",
  goal: "修好 19:15 加 45 和 65 分钟算不出 21:05 的问题，也要处理跨天。读测试，先复现再改代码，跑通所有测试。",
  check: "python",
  project: "",
  state: "accepted",
  verdict: "pass",
  omitted: 0,
  count: 2,
  revision: 7,
  updated: ago(95),
  error: "",
  files: EXAMPLE_FILES,
  steps: [
    { at: ago(140), text: "已在本机准备 3 份文件。尚未交给工程助手。" },
    { at: ago(138), text: "你授权 Codex 处理独立副本。" },
    { at: ago(137), text: "Codex 正在处理 3 份文件。" },
    { at: ago(131), text: "DQX 正在另一份干净副本中独立验收。" },
    { at: ago(130), text: "第 1 版已交回，等你决定。" },
    { at: ago(118), text: "你授权 Codex 从第 1 版继续。 补充要求：跨天和往回减也要对。" },
    { at: ago(117), text: "Codex 正在处理 3 份文件。" },
    { at: ago(110), text: "DQX 正在另一份干净副本中独立验收。" },
    { at: ago(109), text: "第 2 版已交回，等你决定。" },
    { at: ago(95), text: "你采用了第 2 版。可以下载，原项目保持不变。" },
  ],
  versions: [
    {
      n: 1,
      at: ago(130),
      runner: "codex",
      summary: "把时间换成分钟再相加，19:15 加 110 分钟的进位修好了。跨天和往回减还没处理，两条测试没过。",
      verdict: "fail",
      test: `F.F.
======================================================================
FAIL: test_backwards (test_clockwork.ArrivalTest.test_backwards)
----------------------------------------------------------------------
AssertionError: '-1:50' != '23:50'

======================================================================
FAIL: test_next_day (test_clockwork.ArrivalTest.test_next_day)
----------------------------------------------------------------------
AssertionError: '25:30' != '01:30'

----------------------------------------------------------------------
Ran 4 tests in 0.001s

FAILED (failures=2)`,
      changes: [
        {
          path: "clockwork.py",
          kind: "changed",
          diff: `--- a/clockwork.py
+++ b/clockwork.py
@@ -1,3 +1,4 @@
 def shift_time(start: str, minutes: list[int]) -> str:
-    value = int(start.replace(":", "")) + sum(minutes)
-    return f"{value // 100:02d}:{value % 100:02d}"
+    hours, mins = map(int, start.split(":"))
+    total = hours * 60 + mins + sum(minutes)
+    return f"{total // 60:02d}:{total % 60:02d}"`,
        },
      ],
      accepted: false,
    },
    {
      n: 2,
      at: ago(109),
      runner: "codex",
      note: "跨天和往回减也要对。",
      summary: "按一天 1440 分钟取余，跨过午夜和往回减都对了。四条测试全过，测试文件没有改。",
      verdict: "pass",
      test: CLOCK_PASS,
      changes: [{ path: "clockwork.py", kind: "changed", diff: CLOCK_FIX }],
      accepted: true,
    },
  ],
};

const login: Detail = {
  id: "a83f0d6c2e9b47c1b5d8e4f2a6c03b71",
  name: "登录页按钮叠在一起",
  runner: "codex",
  goal: "登录页在手机上两个按钮叠在一起了。先找到原因再改，跑通测试。",
  check: "node",
  project: "",
  state: "ready",
  verdict: "pass",
  omitted: 214,
  count: 1,
  revision: 3,
  updated: ago(22),
  error: "",
  files: ["README.md", "package.json", "src/login.css", "src/login.js", "src/index.html", "test/login.test.js"],
  steps: [
    { at: ago(41), text: "已在本机准备 6 份文件。尚未交给工程助手。" },
    { at: ago(30), text: "你授权 Codex 处理独立副本。" },
    { at: ago(29), text: "Codex 正在处理 6 份文件。" },
    { at: ago(23), text: "DQX 正在另一份干净副本中独立验收。" },
    { at: ago(22), text: "第 1 版已交回，等你决定。" },
  ],
  versions: [
    {
      n: 1,
      at: ago(22),
      runner: "codex",
      summary: "两个按钮各占一半宽度，窄屏上放不下文字就挤到一起。改成可以换行、最小 140px，窄屏时上下排。另加了一条检查换行的测试，原有测试没动。",
      verdict: "pass",
      test: `✔ login form submits once (3.4ms)
✔ buttons wrap on narrow screens (1.2ms)
ℹ tests 2
ℹ pass 2
ℹ fail 0`,
      changes: [
        {
          path: "src/login.css",
          kind: "changed",
          diff: `--- a/src/login.css
+++ b/src/login.css
@@ -12,7 +12,8 @@
 .actions {
   display: flex;
-  gap: 0;
+  flex-wrap: wrap;
+  gap: 12px;
 }
 .actions button {
-  width: 50%;
+  flex: 1 1 140px;
 }`,
        },
        {
          path: "test/layout.test.js",
          kind: "added",
          diff: `--- /dev/null
+++ b/test/layout.test.js
@@ -0,0 +1,8 @@
+import { test } from "node:test";
+import assert from "node:assert/strict";
+import { readFileSync } from "node:fs";
+
+test("buttons wrap on narrow screens", () => {
+  const css = readFileSync("src/login.css", "utf8");
+  assert.match(css, /flex-wrap:\\s*wrap/);
+});`,
        },
      ],
      accepted: false,
    },
  ],
};

const csv: Detail = {
  id: "e2b7c4a91d0f4f6e8c3a5b9d7f1e2c60",
  name: "导出 CSV 时日期少一天",
  runner: "codex",
  goal: "导出的 CSV 里，晚上 8 点以后的记录日期会少一天。查清楚是不是时区的问题，修好并补一条测试。",
  check: "python",
  project: "",
  state: "review",
  omitted: 37,
  count: 0,
  revision: 1,
  updated: ago(6),
  error: "",
  files: ["README.md", "pyproject.toml", "ledger/__init__.py", "ledger/export.py", "ledger/models.py", "ledger/timeutil.py", "tests/__init__.py", "tests/test_export.py", "tests/test_models.py"],
  steps: [{ at: ago(6), text: "已在本机准备 9 份文件。尚未交给工程助手。" }],
  versions: [],
};

let jobs: Detail[] = [csv, login, clock];
const timers = new Map<string, ReturnType<typeof setTimeout>[]>();

export const GET: Record<string, unknown> = {};

/** The answers above are read on every call, so each change rewrites them. */
function publish(): void {
  GET["/jobs"] = { runners: RUNNERS, jobs: jobs.map(({ files: _f, steps: _s, versions: _v, ...job }) => job) } satisfies Catalog;
  for (const job of jobs) GET[`/jobs/${job.id}`] = job;
}
publish();

function refuse(message: string, status: 404 | 409 | 422 = 422): never {
  throw new Rejected(status, { code: { 404: "not_found", 409: "item_conflict", 422: "invalid_request" }[status], message });
}

/** Progress while it works. As on the server, a step is not a change of the job: the revision stays. */
function step(job: Detail, text: string): void {
  job.steps.push({ at: now(), text });
  publish();
}

function save(job: Detail, change: Partial<Detail>, text: string): Detail {
  Object.assign(job, change, { revision: job.revision + 1, updated: now() });
  step(job, text);
  return job;
}

function create(body: Record<string, unknown>): Detail {
  const example = body.example === true;
  const files = example ? EXAMPLE_FILES : ["演示版不拆开压缩包，真实运行时这里列出每个文件"];
  const job: Detail = {
    id: crypto.randomUUID().replaceAll("-", ""),
    name: String(body.name ?? ""),
    runner: body.runner === "dsh" ? "dsh" : "codex",
    goal: String(body.goal ?? ""),
    check: example ? "python" : body.check === "node" || body.check === "none" ? body.check : "python",
    project: String(body.project ?? ""),
    state: "review",
    omitted: 0,
    count: 0,
    revision: 1,
    updated: now(),
    error: "",
    files,
    steps: [{ at: now(), text: `已在本机准备 ${files.length} 份文件。尚未交给工程助手。` }],
    versions: [],
  };
  jobs = [job, ...jobs];
  publish();
  return job;
}

/** A run in the demo takes a few seconds and always hands back the same kind of version. */
function start(job: Detail, runner: Runner, note: string): void {
  const n = job.count + 1;
  timers.set(job.id, [
    setTimeout(() => step(job, `${NAMES[runner]} 正在处理 ${job.files.length} 份文件。`), 1_500),
    setTimeout(() => step(job, job.check === "none" ? "正在核对改动，没有指定测试。" : "DQX 正在另一份干净副本中独立验收。"), 4_000),
    setTimeout(() => {
      const clockwork = job.files.includes("clockwork.py");
      const version: Version = {
        n,
        at: now(),
        runner,
        ...(note ? { note } : {}),
        summary: "演示版：这一版是预先写好的，没有真的运行工程师。真实运行时这里是它自己写的说明。",
        verdict: job.check === "none" ? "none" : "pass",
        test: job.check === "none" ? "" : clockwork ? CLOCK_PASS : "✔ all tests (2.1ms)\nℹ tests 1\nℹ pass 1\nℹ fail 0",
        changes: clockwork ? [{ path: "clockwork.py", kind: "changed", diff: CLOCK_FIX }] : [],
        accepted: false,
      };
      job.versions.push(version);
      timers.delete(job.id);
      save(job, { state: "ready", count: n, verdict: version.verdict }, `第 ${n} 版已交回，等你决定。`);
    }, 5_500),
  ]);
}

function act(job: Detail, body: Record<string, unknown>): unknown {
  const action = body.action;
  if (action === "summary" || action === "download") {
    const v = job.versions.find((x) => x.n === body.version) ?? refuse("找不到这一版。");
    if (action === "download") {
      if (!v.accepted) refuse("先核对结果并采用这版，再下载独立副本。");
      return { name: `DQX-${job.id.slice(0, 8)}-v${v.n}.zip`, data: EMPTY_ZIP };
    }
    const verdict = { pass: "验收通过", fail: "验收未通过", none: "没有指定独立验收" }[v.verdict];
    return {
      text: `${job.name} · 第 ${v.n} 版 · ${NAMES[v.runner]} · ${v.accepted ? "已采用" : "未采用"}\n目标：${job.goal}\n修改：${v.changes.map((c) => c.path).join("、") || "没有修改"}\n独立检查：${verdict}\n工程助手的说明：${v.summary}`,
    };
  }
  if (body.revision !== job.revision) refuse("内容已更新，请刷新后重试。", 409);
  if (action === "run" || action === "again") {
    if (job.state === "running" || (action === "run") !== (job.count === 0)) refuse("请检查最新一版后再开始。");
    if (body.authorized !== true) refuse("每一次委派都需要你确认。");
    const runner: Runner = body.runner === "dsh" ? "dsh" : body.runner === "codex" ? "codex" : job.runner;
    if (!RUNNERS.find((r) => r.id === runner)?.available) refuse(`本机没有找到兼容的 ${NAMES[runner]}，请安装后再试。`);
    const note = typeof body.note === "string" ? body.note : "";
    start(job, runner, note);
    const said = job.count ? `你授权 ${NAMES[runner]} 从第 ${job.count} 版继续。` : `你授权 ${NAMES[runner]} 处理独立副本。`;
    return save(job, { state: "running", runner, error: "" }, note ? `${said} 补充要求：${note}` : said);
  }
  if (action === "stop" && job.state === "running") {
    for (const t of timers.get(job.id) ?? []) clearTimeout(t);
    timers.delete(job.id);
    return save(job, { state: "stopped", error: "" }, "你停止了本轮。未完成的副本不作为新版本。");
  }
  if ((action === "accept" || action === "reject") && job.state === "ready" && job.count) {
    if (action === "reject") return save(job, { state: "rejected" }, `你没有采用第 ${job.count} 版，仍能查看和继续修改。`);
    if (job.verdict === "fail") refuse("验收没通过，不能采用。请保留原测试并让助手再改一版。");
    job.versions[job.count - 1]!.accepted = true;
    return save(job, { state: "accepted" }, `你采用了第 ${job.count} 版。可以下载，原项目保持不变。`);
  }
  return refuse("当前状态不能这样操作。请检查最新一版。");
}

/** Demo writes. Return undefined for a path this screen does not own. */
export function POST(path: string, body: unknown): unknown {
  const fields = (body ?? {}) as Record<string, unknown>;
  if (path === "/jobs") return create(fields);
  const match = /^\/jobs\/([^/]+)$/.exec(path);
  if (!match) return undefined;
  const job = jobs.find((j) => j.id === decodeURIComponent(match[1]!)) ?? refuse("找不到这份内容。", 404);
  return act(job, fields);
}
