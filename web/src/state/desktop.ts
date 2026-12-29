import type { ToolCall } from "./selectors";
import { safeText } from "./describe";

// The executor directs typing with a path to a file, regardless of window focus.
export function desktopKind(args: ToolCall["args"]): string {
  if (args.action === "typing" && "path" in args) return "write";
  return typeof args.action === "string" ? args.action : "";
}

const terminal = new Set(["install", "run", "write", "projects", "create", "serve", "job", "cancel_job", "status", "stop", "restart"]);

export function inTerminal(call: ToolCall): boolean {
  return terminal.has(desktopKind(call.args));
}

export function isCode(args: ToolCall["args"]): boolean {
  const kind = desktopKind(args);
  return kind === "preview" || kind === "open_app" || (kind !== "projects" && terminal.has(kind));
}

function backgroundBuild(call: ToolCall): boolean {
  return call.args.action === "run" && call.result?.content.startsWith(`dqx-job-${call.args.project} running in background.`) === true;
}

export function terminalStatus(call: ToolCall): string {
  if (call.state === "UNKNOWN") return "结果不明";
  if (call.state === "DENIED") return "已拒绝";
  if (call.state === "AWAITING_APPROVAL") return "待确认";
  if (!call.result) return "处理中";
  if (call.result.is_error) return "失败";
  return backgroundBuild(call) ? "后台" : "完成";
}

const str = (v: unknown) => (typeof v === "string" ? safeText(v) : "");
function baseName(path: unknown): string {
  return str(path).split("/").filter(Boolean).pop() ?? "文件";
}

export function desktopAction(call: ToolCall): string {
  const args = call.args;
  switch (desktopKind(args)) {
    case "look": return "查看桌面";
    case "open_url": return "浏览网页";
    case "present": return "在浏览器中展示文档";
    case "launch": return args.app === "terminal" ? "打开终端" : args.app === "files" ? "打开文件管理器" : "打开浏览器";
    case "press": return "按下 " + str(args.key);
    case "hotkey": return "快捷键 " + str(args.keys);
    case "typing": return "输入文字";
    case "scroll": return "滚动页面";
    case "click": return "查看标签或链接";
    case "double_click": return "双击";
    case "write": return "写入 " + baseName(args.path);
    case "projects": return "查看项目和服务";
    case "create": return "创建项目";
    case "run": return backgroundBuild(call) ? "命令在后台运行" : "运行命令";
    case "job": return "查看命令进度";
    case "cancel_job": return "停止后台命令";
    case "serve": return "启动服务";
    case "status": return "查看服务日志";
    case "stop": return "停止服务";
    case "restart": return "重启服务";
    case "open_app": return "打开 " + str(args.project);
    case "install": return "安装依赖";
    case "preview": return "预览 " + baseName(args.path);
    case "confirm_click": return "点击";
    default: return "操作云电脑";
  }
}
