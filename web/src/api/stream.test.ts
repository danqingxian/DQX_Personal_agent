import { describe, expect, it } from "vitest";
import { FrameParser } from "./stream";
import type { Delta, Event } from "./types";

function parse(chunks: string[]) {
  const events: Event[] = [];
  const deltas: Delta[] = [];
  const parser = new FrameParser({ onEvent: (e) => events.push(e), onDelta: (d) => deltas.push(d) });
  for (const chunk of chunks) parser.push(chunk);
  return { events, deltas };
}

describe("FrameParser", () => {
  it("reads committed events, deltas and pings", () => {
    const { events, deltas } = parse([
      'id: 42\nevent: event\ndata: {"id":42,"type":"turn.queued"}\n\n',
      ": ping\n\n",
      'event: delta\ndata: {"turn":"t1","run":1,"text":"你"}\n\n',
    ]);
    expect(events.map((e) => e.id)).toEqual([42]);
    expect(deltas).toEqual([{ turn: "t1", run: 1, text: "你" }]);
  });

  it("joins a frame split across chunks, even inside a multi-byte line", () => {
    const { deltas } = parse(['event: delta\ndata: {"turn":"t1","run":1,', '"text":"好"}\n', "\n"]);
    expect(deltas).toEqual([{ turn: "t1", run: 1, text: "好" }]);
  });

  it("accepts CRLF line endings", () => {
    const { events } = parse(['id: 1\r\nevent: event\r\ndata: {"id":1,"type":"x"}\r\n\r\n']);
    expect(events).toHaveLength(1);
  });
});
