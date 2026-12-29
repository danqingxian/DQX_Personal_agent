import { useLayoutEffect, useRef, useState } from "react";
import { Icon } from "./Icon";

/**
 * The message box. Enter sends, Shift+Enter starts a new line, and Enter while
 * an input method is composing picks the candidate instead of sending.
 */
export function Composer({
  onSend,
  placeholder,
  onStop,
  stopNote,
  closedNote,
  mentions,
}: {
  /** Resolving to false means it was not taken: the words go back into the box. */
  onSend: (text: string) => void | Promise<boolean>;
  placeholder: string;
  /** Present while something is running or waiting: shows a stop button. */
  onStop?: () => void;
  stopNote?: React.ReactNode;
  /** Replaces the box with a sentence, for a thread that no longer takes messages. */
  closedNote?: string;
  /** Names offered after an @, as shown on the page. */
  mentions?: string[];
}) {
  const [text, setText] = useState("");
  const [picked, setPicked] = useState(0);
  const [dismissed, setDismissed] = useState(false);
  const box = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => grow(box.current), [text]);
  const send = () => {
    const trimmed = text.trim();
    if (!trimmed) return;
    const taken = onSend(trimmed);
    // Clearing at once is what stops a second Enter from sending the same text again.
    setText("");
    void taken?.then((ok) => {
      if (!ok) setText((now) => now || trimmed);
    });
  };
  const typed = mentions && !dismissed ? /(?:^|[^a-zA-Z0-9_.])@([^\s@]*)$/.exec(text)?.[1] : undefined;
  const offers = typed === undefined ? [] : (mentions ?? []).filter((m) => m.startsWith(typed));
  const choose = (name: string) => {
    setText(`${text.slice(0, text.length - (typed?.length ?? 0))}${name} `);
    box.current?.focus();
  };
  if (closedNote) {
    return (
      <div className="composer-wrap">
        <p className="closed-note">{closedNote}</p>
      </div>
    );
  }
  return (
    <div className="composer-wrap">
      {stopNote && <div className="stop-note">{stopNote}</div>}
      {offers.length > 0 && (
        <ul className="plain mentions" aria-label="点名">
          {offers.map((name, i) => (
            <li key={name}>
              <button className={i === picked % offers.length ? "on" : ""} onMouseDown={(e) => e.preventDefault()} onClick={() => choose(name)}>
                @{name}
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="composer">
        <textarea
          ref={box}
          aria-label="消息"
          value={text}
          rows={1}
          placeholder={placeholder}
          onChange={(e) => {
            setText(e.target.value);
            setPicked(0);
            setDismissed(false);
          }}
          onKeyDown={(e) => {
            // Safari reports the Enter that confirms a candidate with isComposing false but keyCode 229.
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (offers.length > 0) {
              const at = picked % offers.length;
              const move = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
              if (move || e.key === "Enter" || e.key === "Tab" || e.key === "Escape") e.preventDefault();
              if (move) return setPicked((at + move + offers.length) % offers.length);
              if (e.key === "Enter" || e.key === "Tab") return choose(offers[at] ?? "");
              if (e.key === "Escape") return setDismissed(true);
            }
            if (e.key !== "Enter" || e.shiftKey) return;
            e.preventDefault();
            send();
          }}
        />
        {onStop && (
          <button className="send stop" onClick={onStop} aria-label="停止">
            <Icon name="stop" size={16} />
          </button>
        )}
        <button className="send" onClick={send} disabled={!text.trim()} aria-label="发送">
          <Icon name="send" size={16} />
        </button>
      </div>
    </div>
  );
}

const SIZES_ITSELF = typeof CSS !== "undefined" && CSS.supports("field-sizing", "content");

/** Grow the box with its text where the browser cannot (Safari before field-sizing); CSS caps the height. */
function grow(el: HTMLTextAreaElement | null) {
  if (!el || SIZES_ITSELF) return;
  el.style.height = "auto";
  el.style.height = `${el.scrollHeight}px`;
}
