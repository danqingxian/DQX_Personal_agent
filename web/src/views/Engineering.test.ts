import { describe, expect, it } from "vitest";
import { classify, crc32, inspectZip, limitProblems, pillOf, sortOut, zipFiles } from "./Engineering";

const bytes = (text: string) => new TextEncoder().encode(text);

describe("zipping a folder in the page", () => {
  it("computes the standard CRC-32", () => {
    expect(crc32(bytes("123456789"))).toBe(0xcbf43926);
    expect(crc32(new Uint8Array())).toBe(0);
  });

  it("writes stored entries with UTF-8 names that its own reader lists back", () => {
    const zip = zipFiles([
      { name: "时钟/README.md", data: bytes("# 说明\n") },
      { name: "时钟/clockwork.py", data: bytes("print(1)\n") },
    ]);
    const v = new DataView(zip.buffer);
    expect(v.getUint32(0, true)).toBe(0x04034b50);
    expect(v.getUint16(6, true)).toBe(0x0800); // names are UTF-8
    expect(v.getUint16(8, true)).toBe(0); // stored
    expect(v.getUint32(14, true)).toBe(crc32(bytes("# 说明\n")));
    expect(inspectZip(zip.buffer)).toEqual(["时钟/README.md", "时钟/clockwork.py"]);
  });

  it("reads an empty zip as no files and junk as no zip", () => {
    expect(inspectZip(zipFiles([]).buffer)).toEqual([]);
    expect(inspectZip(bytes("not a zip at all, just some text here").buffer)).toBeNull();
  });
});

describe("what goes into the copy", () => {
  it("leaves out what the server leaves out and stops at private files", () => {
    expect(classify("app/src/main.py")).toBe("keep");
    expect(classify("app/node_modules/x/index.js")).toBe("skip");
    expect(classify("app/.git/HEAD")).toBe("skip");
    expect(classify("app/__pycache__/m.pyc")).toBe("skip");
    expect(classify("app/.env.local")).toBe("private");
    expect(classify("app/certs/server.PEM")).toBe("private");
    expect(classify("app/.ssh/id_ed25519")).toBe("private");
    // A private file inside a skipped folder is skipped, as on the server.
    expect(classify("app/node_modules/pkg/.env")).toBe("skip");
  });

  it("counts what is left out and names at most four private files", () => {
    const paths = ["a/x.py", "a/.git/config", "a/.env", "a/b.key", "a/c.pem", "a/d.p12", "a/e.pfx"];
    const out = sortOut(paths, (p) => p);
    expect(out.skipped).toBe(1);
    expect(out.keep).toHaveLength(6);
    expect(out.flagged).toEqual(["a/.env", "a/b.key", "a/c.pem", "a/d.p12"]);
  });

  it("says each limit the server would refuse", () => {
    expect(limitProblems(3, 1024, [])).toEqual([]);
    expect(limitProblems(1201, 6 * 1024 * 1024, ["a/.env"])).toEqual([
      "打包后有 6.0 MiB，需要小于 6 MiB。",
      "里面有 1201 个文件，最多 1200 个。",
      "里面有不该带的内容，比如 a/.env。请去掉后再选。",
    ]);
    expect(limitProblems(0, 22, [])).toEqual(["里面没有能交的文件。"]);
  });
});

describe("a job's status", () => {
  it("reads a returned version whose tests failed as a failure, not as waiting", () => {
    expect(pillOf("ready", "pass")).toEqual({ text: "待核对", tone: "wait" });
    expect(pillOf("ready", "fail")).toEqual({ text: "测试没过", tone: "bad" });
    expect(pillOf("accepted", "pass")).toEqual({ text: "已采用", tone: "done" });
    expect(pillOf("review", undefined)).toEqual({ text: "等你授权", tone: "wait" });
  });
});
