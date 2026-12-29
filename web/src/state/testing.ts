import type { Snapshot } from "../api/types";

/** A snapshot of a session with nothing in it, for tests to fill in. */
export const BLANK: Snapshot = {
  cursor: 0, messages: [], turns: [], interactions: [], tool_runs: [], refused: [], items: [], notifications: [],
  timers: [], watches: [], bots: [], threads: [], group: null, timeline: [], compactions: [],
};
