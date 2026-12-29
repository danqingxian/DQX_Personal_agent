import { failure } from "../api/errors";

/** One of the owner's signed-in devices. Only its digest is on the server, so its token is never listed. */
export interface Device {
  id: string;
  name: string;
  created_at: number;
  seen_at: number;
  push: boolean;
  current: boolean;
}

export interface Devices {
  devices: Device[];
  /** Null when this browser uses the access token itself. */
  current: string | null;
  push_key: string | null;
}

const LINK = /^#pair=([\w-]{16,64})$/;

/** The code in a pairing link. It sits after `#`, so it never reaches a server log. */
export const offered = (hash: string): string | null => LINK.exec(hash)?.[1] ?? null;
export const pairLink = (origin: string, code: string): string => `${origin}/#pair=${code}`;

/** An address other devices cannot open. */
export const onlyHere = (hostname: string): boolean => /^(localhost|127\.|\[::1\]|.*\.localhost$)/.test(hostname);

export function deviceName(agent: string): string {
  if (/iPhone/.test(agent)) return "iPhone";
  if (/iPad/.test(agent)) return "iPad";
  if (/Android/.test(agent)) return "安卓手机";
  if (/Macintosh/.test(agent)) return "Mac 浏览器";
  if (/Windows/.test(agent)) return "Windows 浏览器";
  return "我的设备";
}

/** Trades the code for this device's own token. It is said once, so a lost answer needs a new code. */
export async function claim(code: string, name: string): Promise<string> {
  const response = await fetch("/api/devices/claim", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code, name }),
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) throw await failure(response);
  return ((await response.json()) as { token: string }).token;
}
