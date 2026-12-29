import { Rejected } from "../api/errors";
import * as computer from "./tools/computer";
import * as helpers from "./tools/helpers";
import * as jobs from "./tools/jobs";
import * as pages from "./tools/pages";
import * as records from "./tools/records";
import * as watch from "./tools/watch";

const SCREENS = [jobs, records, watch, helpers, computer, pages];

/**
 * The demo answers for the page tools. Each screen keeps its own in `./tools/`;
 * anything else is refused the way the server refuses an unknown path.
 */
export function tools(method: "GET" | "POST", path: string, body?: unknown): unknown {
  for (const screen of SCREENS) {
    const answer = method === "GET" ? screen.GET[path] : screen.POST(path, body);
    if (answer !== undefined) return structuredClone(answer);
  }
  throw new Rejected(404, { code: "not_found", message: "演示版里没有这一项。" });
}
