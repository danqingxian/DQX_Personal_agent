import { useRef, useState } from "react";
import type { Attachment } from "../api/pages";
import { base64, followFile, inApp, pickFile } from "../host";
import { explain, linksIn } from "../state/tasks";
import type { Store } from "../state/store";
import { Icon } from "./Icon";

export interface Attached {
  key: string;
  name: string;
  source: Attachment;
}

const ACCEPT = ".xlsx,.docx,.txt,.md,.markdown,.csv,.tsv,.ics,.eml,.json";
const LIMIT = 1024 * 1024;

/** Where a task's material comes from: a file, a link, or pasted text. */
export function Attach({ store, onAdd, disabled }: { store: Store; onAdd: (added: Attached[]) => void; disabled?: boolean }) {
  const [open, setOpen] = useState<"link" | "text" | null>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const input = useRef<HTMLInputElement>(null);

  const guard = async (work: () => Promise<void>) => {
    setBusy(true);
    setProblem("");
    try {
      await work();
    } catch (error) {
      setProblem(explain(error));
    } finally {
      setBusy(false);
    }
  };
  const fromApp = () =>
    guard(async () => {
      const picked = await pickFile();
      if (!picked) return;
      const { ref, name } = await store.tasks.upload(picked.name, picked.content);
      await followFile(picked.key, ref);
      onAdd([{ key: ref, name, source: { type: "file", ref } }]);
    });
  const fromBrowser = (files: File[]) =>
    guard(async () => {
      for (const file of files) {
        if (file.size > LIMIT) {
          setProblem(`「${file.name}」超过 1 MB，先拆小一点。`);
          continue;
        }
        const { ref, name } = await store.tasks.upload(file.name, await base64(file));
        onAdd([{ key: ref, name, source: { type: "file", ref } }]);
      }
    });
  const addText = () => {
    const value = text.trim();
    if (!value) return;
    if (open === "link") {
      const links = linksIn(value);
      if (links.length === 0) return setProblem("要一个 https:// 开头的公开链接。");
      onAdd(links.map((source) => ({ key: "url" in source ? source.url : "", name: "url" in source ? source.url : "", source })));
    } else {
      const name = value.split("\n", 1)[0]?.slice(0, 24) ?? "贴的文字";
      onAdd([{ key: `text-${Date.now()}`, name, source: { type: "text", name, text: value } }]);
    }
    setText("");
    setOpen(null);
    setProblem("");
  };
  const toggle = (kind: "link" | "text") => {
    setOpen(open === kind ? null : kind);
    setText("");
    setProblem("");
  };
  return (
    <div className="attach">
      <div className="attach-row">
        <button type="button" className="btn btn-soft" disabled={disabled || busy} onClick={() => (inApp ? void fromApp() : input.current?.click())}>
          <Icon name="file" /> {busy ? "正在读…" : "文件"}
        </button>
        <button type="button" className="btn btn-soft" disabled={disabled} aria-expanded={open === "link"} onClick={() => toggle("link")}>
          <Icon name="link" /> 链接
        </button>
        <button type="button" className="btn btn-soft" disabled={disabled} aria-expanded={open === "text"} onClick={() => toggle("text")}>
          <Icon name="book" /> 贴文字
        </button>
        <input
          ref={input}
          type="file"
          hidden
          multiple
          accept={ACCEPT}
          aria-label="选文件"
          onChange={(e) => {
            const files = [...(e.target.files ?? [])];
            e.target.value = "";
            void fromBrowser(files);
          }}
        />
      </div>
      {open && (
        <div className="attach-form">
          <textarea
            className="card-note"
            autoFocus
            rows={open === "link" ? 1 : 5}
            aria-label={open === "link" ? "链接" : "文字"}
            placeholder={open === "link" ? "https://…" : "聊天记录、订单、表格，直接贴进来"}
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (open !== "link" || e.key !== "Enter" || e.nativeEvent.isComposing) return;
              e.preventDefault();
              addText();
            }}
          />
          <button type="button" className="btn btn-primary" disabled={!text.trim()} onClick={addText}>
            加上
          </button>
        </div>
      )}
      {problem && (
        <p className="card-state bad" role="alert">
          {problem}
        </p>
      )}
    </div>
  );
}
