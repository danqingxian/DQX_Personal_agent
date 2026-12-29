// What the Mac app adds to the same web page: a picked file keeps being followed, and the system shows a notice.
// In a browser there is no host, and the page works without it.

export interface PickedFile {
  /** Names the original inside the app. Its path never reaches the page. */
  key: string;
  name: string;
  /** base64 */
  content: string;
}

interface Bridge {
  postMessage(message: object): Promise<unknown>;
}

declare global {
  interface Window {
    webkit?: { messageHandlers?: { dqx?: Bridge } };
    /** Called by the app when a followed file changed. False means nobody needs the file any more; a rejection is tried again. */
    dqxFileChanged?: (ref: string, content: string) => Promise<boolean>;
  }
}

const bridge = typeof window === "undefined" ? undefined : window.webkit?.messageHandlers?.dqx;

export const inApp = bridge !== undefined;

/** A provisioned native window already authenticated its SSH tunnel. */
export async function localLogin(): Promise<string | null> {
  if (!bridge) return null;
  const value = await bridge.postMessage({ type: "localLogin" });
  return typeof value === "string" && value ? value : null;
}

export async function pairMac(uri: string): Promise<boolean> {
  return (await bridge?.postMessage({ type: "pair", uri })) === true;
}

export async function pickFile(): Promise<PickedFile | null> {
  return ((await bridge?.postMessage({ type: "pick" })) as PickedFile | null | undefined) ?? null;
}

/** From now on the app sends each new version of the picked file under this reference. */
export async function followFile(key: string, ref: string): Promise<void> {
  await bridge?.postMessage({ type: "follow", key, ref });
}

/** Tells the app where changed files go. It answers with what changed while the page was closed. */
export function onFileChanged(send: (ref: string, content: string) => Promise<boolean>): void {
  if (!bridge) return;
  window.dqxFileChanged = send;
  void bridge.postMessage({ type: "ready" });
}

/** Shown on a locked screen too, so the text says that something happened and never what. */
export function notify(id: string, text: string, route: string): void {
  void bridge?.postMessage({ type: "notify", id, text, route });
}

export async function base64(file: Blob): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}
