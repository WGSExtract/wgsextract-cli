// The versioned one-time acknowledgement that shows health and medicine tasks.
// Driven by policy/defaults/clinical.json (consent_version + storage_key):
// desktop keeps it in bundle state (state.json) across origin changes, while
// localStorage covers the browser preview.

import {
  healthGateConsentVersion,
  healthGateStorageKey,
  isHealthGateAcknowledged,
  normalizeHealthGateConsentVersion,
  parseStoredHealthGateVersion,
} from "../../../app/shared/policy.ts";

const storageKey = healthGateStorageKey();
const requiredConsentVersion = healthGateConsentVersion();

function readStoredVersion() {
  try {
    return parseStoredHealthGateVersion(localStorage.getItem(storageKey));
  } catch {
    return 0;
  }
}

let acknowledgedVersion = $state(readStoredVersion());
let persist: ((version: number) => void) | undefined;

export const healthTasks = {
  get consentVersion() {
    return requiredConsentVersion;
  },
  get acknowledgedVersion() {
    return acknowledgedVersion;
  },
  get acknowledged() {
    return isHealthGateAcknowledged(acknowledgedVersion, requiredConsentVersion);
  },
  acknowledge() {
    acknowledgedVersion = Math.max(acknowledgedVersion, requiredConsentVersion);
    try {
      localStorage.setItem(storageKey, String(acknowledgedVersion));
    } catch {
      /* In-memory only. */
    }
    persist?.(acknowledgedVersion);
  },
  /** Applies the saved desktop choice and saves later acknowledgements there too. */
  connect(saved: boolean | number | undefined, save?: (version: number) => void) {
    const savedVersion = normalizeHealthGateConsentVersion(saved);
    if (savedVersion > acknowledgedVersion) acknowledgedVersion = savedVersion;
    persist = save;
    if (isHealthGateAcknowledged(acknowledgedVersion, requiredConsentVersion) && savedVersion < acknowledgedVersion) {
      save?.(acknowledgedVersion);
    }
  },
};
