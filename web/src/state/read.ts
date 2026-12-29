import { useSyncExternalStore } from "react";

// How far the owner has read each chat, on this device. Kept by key: a thread, or the group.
const KEY = "dqx.read";

export type Marks = Readonly<Record<string, number>>;

let marks: Marks = load();
const listeners = new Set<() => void>();

function load(): Marks {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(KEY) ?? "{}");
    if (!raw || typeof raw !== "object") return {};
    return Object.fromEntries(Object.entries(raw).filter(([, v]) => typeof v === "number"));
  } catch {
    return {};
  }
}

/** Moves a chat's mark forward; it never goes back. */
export function markRead(key: string, upto: number): void {
  if ((marks[key] ?? -1) >= upto) return;
  marks = { ...marks, [key]: upto };
  try {
    localStorage.setItem(KEY, JSON.stringify(marks));
  } catch {
    // A full or blocked storage only costs the marks on the next visit.
  }
  for (const l of listeners) l();
}

/** A chat seen for the first time starts read, so the old history is not all new. */
export function seedRead(key: string, upto: number): void {
  if (marks[key] === undefined) markRead(key, upto);
}

export function useReadMarks(): Marks {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => marks,
  );
}
