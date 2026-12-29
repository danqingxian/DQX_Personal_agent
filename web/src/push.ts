// Knocks on this device when something waits for the owner. The service worker shows one fixed line:
// what it is about never passes through a push service or onto a locked screen.
import type { Call } from "./state/macs";

export type PushState = "on" | "off" | "blocked" | "insecure" | "install" | "unsupported";

/** Why this browser can or cannot be knocked on, before anything is asked of the owner. */
export async function pushState(): Promise<PushState> {
  if (!window.isSecureContext) return "insecure";
  if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
    // An iPhone offers push only to a page kept on the home screen.
    return /iPhone|iPad/.test(navigator.userAgent) ? "install" : "unsupported";
  }
  if (Notification.permission === "denied") return "blocked";
  const worker = await navigator.serviceWorker.getRegistration();
  return (await worker?.pushManager.getSubscription()) ? "on" : "off";
}

function bytes(key: string): Uint8Array<ArrayBuffer> {
  const text = atob(key.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(text, (c) => c.charCodeAt(0));
}

export async function startPush(call: Call, key: string): Promise<PushState> {
  // Safari asks only in the same turn as the tap, so this comes first.
  if ((await Notification.requestPermission()) !== "granted") return "blocked";
  await navigator.serviceWorker.register("/sw.js");
  const worker = await navigator.serviceWorker.ready;
  // A subscription made for another DQX's key would be refused by the service.
  await (await worker.pushManager.getSubscription())?.unsubscribe();
  const made = await worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes(key) });
  await call("PUT", "/devices/push", { endpoint: made.endpoint });
  return "on";
}

export async function stopPush(call: Call): Promise<PushState> {
  await call("DELETE", "/devices/push");
  const worker = await navigator.serviceWorker.getRegistration();
  await (await worker?.pushManager.getSubscription())?.unsubscribe();
  return "off";
}
