// The one-time acknowledgement that shows health and medicine tasks. The
// desktop keeps it in the bundle state, since each launch uses a new origin
// and so a new localStorage; localStorage covers the browser preview.

const storageKey = "wgse-next-health-acknowledged";

function readStored() {
  try {
    return localStorage.getItem(storageKey) === "true";
  } catch {
    return false;
  }
}

let acknowledged = $state(readStored());
let persist: (() => void) | undefined;

export const healthTasks = {
  get acknowledged() {
    return acknowledged;
  },
  acknowledge() {
    acknowledged = true;
    try {
      localStorage.setItem(storageKey, "true");
    } catch {
      /* In-memory only. */
    }
    persist?.();
  },
  /** Applies the saved desktop choice and saves later acknowledgements there too. */
  connect(saved: boolean | undefined, save?: () => void) {
    if (saved) acknowledged = true;
    persist = save;
    if (acknowledged && !saved) save?.();
  },
};
