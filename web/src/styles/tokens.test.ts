import { describe, expect, it } from "vitest";
import tokens from "./tokens.css?raw";

/** Every token as [light, dark]; a token written once applies to both. */
function read(css: string): Map<string, [string, string]> {
  const out = new Map<string, [string, string]>();
  for (const match of css.matchAll(/--([a-z-]+):\s*([^;]+);/g)) {
    const name = match[1] ?? "";
    const value = (match[2] ?? "").trim();
    const pair = /^light-dark\((#[0-9a-f]{6}),\s*(#[0-9a-f]{6})\)/i.exec(value);
    if (pair?.[1] && pair[2]) out.set(name, [pair[1], pair[2]]);
    else if (/^#[0-9a-f]{6}$/i.test(value)) out.set(name, [value, value]);
  }
  return out;
}

function luminance(hex: string): number {
  const channel = (i: number) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(1) + 0.7152 * channel(3) + 0.0722 * channel(5);
}

function contrast(a: string, b: string): number {
  const [x, y] = [luminance(a), luminance(b)];
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}

// Text and the grounds it is set on. Small text included, so all need 4.5:1 (WCAG AA).
const TEXT: [string, string[]][] = [
  ["ink", ["shell", "list", "bg", "surface", "panel", "hover", "bubble", "soft"]],
  ["muted", ["shell", "list", "bg", "surface", "panel"]],
  ["muted-strong", ["shell", "hover", "bubble", "soft"]],
  ["link", ["list", "bg", "surface", "panel"]],
  ["on-accent", ["accent", "accent-hover"]],
  ["on-stop", ["stop"]],
  ["wait", ["wait-soft", "bg", "hover"]],
  ["done", ["done-soft", "bg"]],
  ["stop", ["stop-soft", "bg"]],
];

describe("colour tokens", () => {
  const set = read(tokens);
  for (const [side, at] of [["light", 0], ["dark", 1]] as const) {
    for (const [text, grounds] of TEXT) {
      for (const ground of grounds) {
        it(`${side}: --${text} on --${ground} reads at 4.5:1`, () => {
          const fg = set.get(text);
          const bg = set.get(ground);
          if (!fg || !bg) throw new Error(`missing --${text} or --${ground}`);
          expect(contrast(fg[at], bg[at])).toBeGreaterThanOrEqual(4.5);
        });
      }
    }
  }
});
