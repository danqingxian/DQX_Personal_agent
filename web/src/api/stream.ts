import { failure } from "./errors";
import type { Delta, Event } from "./types";

export interface StreamHandlers {
  onOpen(): void;
  onEvent(event: Event): void;
  onDelta(delta: Delta): void;
}

/**
 * Parses a server-sent event stream: `event` frames carry committed events,
 * `delta` frames carry previews, and comment lines are keep-alive pings.
 * Kept separate from fetch so it can be tested on plain strings.
 */
export class FrameParser {
  private buffer = "";

  constructor(private readonly handlers: Pick<StreamHandlers, "onEvent" | "onDelta">) {}

  push(chunk: string): void {
    this.buffer += chunk.replace(/\r\n/g, "\n");
    let end = this.buffer.indexOf("\n\n");
    while (end !== -1) {
      this.frame(this.buffer.slice(0, end));
      this.buffer = this.buffer.slice(end + 2);
      end = this.buffer.indexOf("\n\n");
    }
  }

  private frame(text: string): void {
    let kind = "message";
    const data: string[] = [];
    for (const line of text.split("\n")) {
      if (line === "" || line.startsWith(":")) continue;
      const colon = line.indexOf(":");
      const field = colon === -1 ? line : line.slice(0, colon);
      const value = colon === -1 ? "" : line.slice(colon + 1).replace(/^ /, "");
      if (field === "event") kind = value;
      else if (field === "data") data.push(value);
    }
    if (data.length === 0) return;
    const payload: unknown = JSON.parse(data.join("\n"));
    if (kind === "event") this.handlers.onEvent(payload as Event);
    else if (kind === "delta") this.handlers.onDelta(payload as Delta);
  }
}

/** The server pings every 15 s; silence for this long means the connection is dead. */
export const SILENCE_MS = 40_000;

/**
 * Reads the event stream once, until it ends, errors, goes silent or is aborted.
 * Reconnecting is the caller's job, so the cursor stays in one place.
 */
export async function readEvents(
  url: string,
  headers: Record<string, string>,
  signal: AbortSignal,
  handlers: StreamHandlers,
): Promise<void> {
  const silence = new AbortController();
  const both = AbortSignal.any([signal, silence.signal]);
  let timer = setTimeout(() => silence.abort(), SILENCE_MS);
  try {
    const response = await fetch(url, { headers: { ...headers, Accept: "text/event-stream" }, signal: both });
    if (!response.ok) throw await failure(response);
    if (!response.body) throw new TypeError("event stream has no body");
    handlers.onOpen();
    const parser = new FrameParser(handlers);
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      clearTimeout(timer);
      timer = setTimeout(() => silence.abort(), SILENCE_MS);
      parser.push(value);
    }
  } finally {
    clearTimeout(timer);
  }
}
