import { writable } from "svelte/store";

// Streamed setup and workspace moves stop when their page unloads, so the
// interface switch waits for them.
let active = 0;
export const localWorkBusy = writable(false);

export async function holdLocalWork<T>(work: () => Promise<T>): Promise<T> {
  localWorkBusy.set(++active > 0);
  try {
    return await work();
  } finally {
    localWorkBusy.set(--active > 0);
  }
}
