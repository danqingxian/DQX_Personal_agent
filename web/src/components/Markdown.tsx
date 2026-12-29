import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import type { JSX, ReactNode } from "react";

type TextRenderer = (s: string) => ReactNode;
type Block =
  | { kind: "paragraph" | "heading"; text: string; level?: number }
  | { kind: "code"; text: string; language: string }
  | { kind: "quote"; blocks: Block[] }
  | { kind: "list"; ordered: boolean; start: number; items: { blocks: Block[]; task?: boolean }[] }
  | { kind: "table"; rows: string[][]; align: ("left" | "center" | "right" | undefined)[] }
  | { kind: "hr" };

const fence = (s: string) => /^\s*(`{3,}|~{3,})(.*)$/.exec(s);
const marker = (s: string) => /^( *)([-*+]|\d+[.)]) +(.*)$/.exec(s);
const heading = (s: string) => /^ {0,3}(#{1,6}) (.*)$/.exec(s);
const rule = (s: string) => /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(s.replace(/ /g, ""));
const quote = (s: string) => /^\s*> ?/.test(s);
const normalize = (s: string) => s.replace(/\r\n?/g, "\n");

function cells(line: string): string[] {
  const parts: string[] = [];
  let part = "";
  for (let i = 0; i < line.length; i++) {
    if (line[i] === "\\" && i + 1 < line.length) { part += line.slice(i, i + 2); i++; }
    else if (line[i] === "|") { parts.push(part.trim()); part = ""; }
    else part += line[i];
  }
  parts.push(part.trim());
  if (line.trim().startsWith("|")) parts.shift();
  if (line.trim().endsWith("|") && !/\\\|\s*$/.test(line)) parts.pop();
  return parts;
}

function tableAlign(header: string, separator?: string): Block & { kind: "table" } | undefined {
  if (!separator || !header.includes("|")) return;
  const row = cells(separator);
  if (!row.length || row.length !== cells(header).length || !row.every((s) => /^:?-+:?$/.test(s))) return;
  return {
    kind: "table", rows: [cells(header)],
    align: row.map((s) => s.startsWith(":") ? (s.endsWith(":") ? "center" : "left") : s.endsWith(":") ? "right" : undefined),
  };
}

// Regex groups and lines past the end read as empty strings.
const g = (m: RegExpExecArray, n: number) => m[n] ?? "";

function parse(lines: string[]): Block[] {
  const blocks: Block[] = [];
  const at = (k: number) => lines[k] ?? "";
  const startsBlock = (k: number) => fence(at(k)) || heading(at(k)) || marker(at(k)) || rule(at(k)) || quote(at(k)) || tableAlign(at(k), lines[k + 1]);
  let i = 0;
  while (i < lines.length) {
    const line = at(i);
    if (!line.trim()) { i++; continue; }
    const f = fence(line), h = heading(line), m = marker(line);
    const table = tableAlign(line, lines[i + 1]);
    if (f) {
      const content: string[] = [];
      i++;
      const close = new RegExp(`^\\s*${g(f, 1).charAt(0)}{${g(f, 1).length},}\\s*$`);
      while (i < lines.length && !close.test(at(i))) content.push(at(i++));
      if (i < lines.length) i++;
      blocks.push({ kind: "code", language: g(f, 2).trim(), text: content.join("\n").replace(/\n+$/, "") });
    } else if (table) {
      i += 2;
      while (i < lines.length && at(i).trim() && at(i).includes("|")) table.rows.push(cells(at(i++)));
      blocks.push(table);
    } else if (h) {
      blocks.push({ kind: "heading", level: Math.min(g(h, 1).length, 3), text: g(h, 2) }); i++;
    } else if (rule(line)) {
      blocks.push({ kind: "hr" }); i++;
    } else if (quote(line)) {
      const content: string[] = [];
      while (i < lines.length && quote(at(i))) content.push(at(i++).replace(/^\s*> ?/, ""));
      blocks.push({ kind: "quote", blocks: parse(content) });
    } else if (m) {
      const indent = g(m, 1).length, ordered = /\d/.test(g(m, 2));
      const list: Block & { kind: "list" } = { kind: "list", ordered, start: ordered ? parseInt(g(m, 2), 10) : 1, items: [] };
      while (i < lines.length) {
        const item = marker(at(i));
        if (!item || g(item, 1).length !== indent || /\d/.test(g(item, 2)) !== ordered) break;
        const task = /^\[([ xX])\] (.*)$/.exec(g(item, 3));
        const content = [task ? g(task, 2) : g(item, 3)];
        i++;
        while (i < lines.length) {
          if (!at(i).trim()) {
            let next = i + 1;
            while (next < lines.length && !at(next).trim()) next++;
            const nextMarker = next < lines.length ? marker(at(next)) : null;
            if (nextMarker && g(nextMarker, 1).length >= indent) { i = next; continue; }
            if (next < lines.length && leading(at(next)) >= indent + 2) { content.push(""); i++; continue; }
            break;
          }
          if (leading(at(i)) < indent + 2) break;
          content.push(at(i++).slice(indent + 2));
        }
        list.items.push(task ? { blocks: parse(content), task: g(task, 1).toLowerCase() === "x" } : { blocks: parse(content) });
      }
      blocks.push(list);
    } else {
      const content = [at(i++)];
      while (i < lines.length && at(i).trim() && !startsBlock(i)) content.push(at(i++));
      blocks.push({ kind: "paragraph", text: content.join("\n") });
    }
  }
  return blocks;
}

function leading(s: string): number {
  return /^ */.exec(s)?.[0].length ?? 0;
}

function escaped(s: string, i: number): boolean {
  let count = 0;
  while (i > 0 && s[--i] === "\\") count++;
  return count % 2 === 1;
}

function closing(s: string, delimiter: string, start: number): number {
  let i = s.indexOf(delimiter, start);
  while (i !== -1 && escaped(s, i)) i = s.indexOf(delimiter, i + delimiter.length);
  return i;
}

function linkAt(s: string): { label: string; url: string; length: number } | undefined {
  const offset = s.startsWith("![") ? 2 : s.startsWith("[") ? 1 : 0;
  if (!offset) return;
  const end = closing(s, "](", offset);
  if (end < 0) return;
  let depth = 1, i = end + 2;
  for (; i < s.length; i++) {
    if (escaped(s, i)) continue;
    if (s[i] === "(") depth++;
    if (s[i] === ")" && --depth === 0) break;
  }
  if (depth) return;
  return { label: s.slice(offset, end) || (offset === 2 ? "图片" : ""), url: s.slice(end + 2, i), length: i + 1 };
}

function inline(s: string, renderText: TextRenderer, links = true): ReactNode[] {
  const nodes: ReactNode[] = [];
  let plain = "", i = 0;
  const flush = () => { if (plain) { nodes.push(<Fragment key={nodes.length}>{renderText(plain)}</Fragment>); plain = ""; } };
  while (i < s.length) {
    if (s[i] === "\\" && /[*_`[\]|\\]/.test(s[i + 1] ?? "")) { plain += s[i + 1]; i += 2; continue; }
    if (s[i] === "\n") { flush(); nodes.push(<br key={nodes.length} />); i++; continue; }
    if (s[i] === "`") {
      const delimiter = /^`+/.exec(s.slice(i))?.[0] ?? "`";
      const end = closing(s, delimiter, i + delimiter.length);
      if (end >= 0 && !s.slice(i, end).includes("\n")) {
        flush(); nodes.push(<code className="md-inline-code" key={nodes.length}>{s.slice(i + delimiter.length, end)}</code>);
        i = end + delimiter.length; continue;
      }
      plain += delimiter; i += delimiter.length; continue;
    }
    const link = links ? linkAt(s.slice(i)) : undefined;
    if (link) {
      flush();
      nodes.push(/^(https?:\/\/|mailto:)/.test(link.url)
        ? <a key={nodes.length} href={link.url} target="_blank" rel="noopener noreferrer">{inline(link.label, renderText, false)}</a>
        : <Fragment key={nodes.length}>{renderText(link.label)}</Fragment>);
      i += link.length; continue;
    }
    const url = links ? /^https?:\/\/[^\s<>`]+/.exec(s.slice(i))?.[0].replace(/[.,;:!?)。，；：！？）」]+$/, "") : undefined;
    if (url) {
      flush(); nodes.push(<a key={nodes.length} href={url} target="_blank" rel="noopener noreferrer">{url}</a>); i += url.length; continue;
    }
    // Pair directly, including beside CJK; single underscores stay plain text.
    const delimiter = ["**", "__", "~~", "*"].find((d) => s.startsWith(d, i));
    if (delimiter) {
      const end = closing(s, delimiter, i + delimiter.length);
      // "5 * 3 * 2" is arithmetic: no space just inside the delimiters.
      if (end > i + delimiter.length && !s.slice(i, end).includes("\n") && !/\s/.test(s.charAt(i + delimiter.length)) && !/\s/.test(s.charAt(end - 1))) {
        flush();
        const Tag = delimiter === "~~" ? "del" : delimiter === "*" ? "em" : "strong";
        nodes.push(<Tag key={nodes.length}>{inline(s.slice(i + delimiter.length, end), renderText, links)}</Tag>);
        i = end + delimiter.length; continue;
      }
      plain += delimiter; i += delimiter.length; continue;
    }
    plain += s.charAt(i++);
  }
  flush();
  return nodes;
}

function CodeBlock({ text, language }: { text: string; language: string }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  async function copy() {
    try {
      if (!navigator.clipboard?.writeText) return;
      await navigator.clipboard.writeText(text);
      setCopied(true);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 1500);
    } catch { /* Clipboard access can be denied. */ }
  }
  return (
    <div className="md-code">
      <div className="md-code-head"><span className="md-code-lang">{language || "代码"}</span><button type="button" className="md-copy" aria-label="复制代码" onClick={copy}>{copied ? "已复制" : "复制"}</button></div>
      <pre><code>{text}</code></pre>
    </div>
  );
}

function renderBlocks(blocks: Block[], renderText: TextRenderer, tail?: ReactNode, tight = false): ReactNode {
  if (!blocks.length) return tail;
  return blocks.map((block, index) => {
    const end = index === blocks.length - 1 ? tail : undefined;
    let node: ReactNode;
    switch (block.kind) {
      case "paragraph":
        // Existing replies use every single newline as a hard break.
        node = tight ? <>{inline(block.text, renderText)}{end}</> : <p>{inline(block.text, renderText)}{end}</p>;
        break;
      case "heading": {
        const Tag = block.level === 1 ? "h3" : block.level === 2 ? "h4" : "h5";
        node = <Tag className={`md-h${block.level}`}>{inline(block.text, renderText)}{end}</Tag>;
        break;
      }
      case "code": node = <><CodeBlock text={block.text} language={block.language} />{end}</>; break;
      case "hr": node = <><hr />{end}</>; break;
      case "quote": node = <blockquote>{renderBlocks(block.blocks, renderText, end)}</blockquote>; break;
      case "list": {
        const Tag = block.ordered ? "ol" : "ul";
        node = <Tag start={block.ordered && block.start !== 1 ? block.start : undefined}>{block.items.map((item, j) => (
          <li key={j} className={item.task !== undefined ? "md-task" : undefined}>
            {item.task !== undefined && <span className="md-check" aria-hidden>{item.task ? "☑" : "☐"}</span>}
            {renderBlocks(item.blocks, renderText, j === block.items.length - 1 ? end : undefined, true)}
          </li>
        ))}</Tag>;
        break;
      }
      case "table": {
        const row = (values: string[], head: boolean) => block.align.map((align, j) => {
          const Tag = head ? "th" : "td";
          return <Tag key={j} style={align ? { textAlign: align } : undefined}>{inline(values[j] ?? "", renderText)}</Tag>;
        });
        node = <><div className="md-table"><table><thead><tr>{row(block.rows[0] ?? [], true)}</tr></thead><tbody>{block.rows.slice(1).map((values, j) => <tr key={j}>{row(values, false)}</tr>)}</tbody></table></div>{end}</>;
        break;
      }
    }
    return <Fragment key={index}>{node}</Fragment>;
  });
}

export function Markdown({ text, renderText = (s) => s, tail }: {
  text: string;
  /** Called for every plain-text leaf, excluding code and URLs. */
  renderText?: TextRenderer;
  /** Streaming caret at the end of the last block. */
  tail?: ReactNode;
}): JSX.Element {
  // Every row re-renders while a reply streams; only the changed text is parsed again.
  const blocks = useMemo(() => parse(normalize(text).split("\n")), [text]);
  return <div className="md">{renderBlocks(blocks, renderText, tail)}</div>;
}

const blockCache = new Map<string, boolean>();

export function hasBlocks(text: string): boolean {
  const cached = blockCache.get(text);
  if (cached !== undefined) return cached;
  const containsBlock = (blocks: Block[]): boolean => blocks.some((block) =>
    block.kind === "list" ? block.items.some((item) => containsBlock(item.blocks)) : block.kind !== "paragraph",
  );
  // Asked for every message on every render; a streaming reply adds a new text per delta, so keep it small.
  if (blockCache.size > 300) blockCache.clear();
  const found = containsBlock(parse(normalize(text).split("\n")));
  blockCache.set(text, found);
  return found;
}
