import { createSubscriber } from "svelte/reactivity";
import { activeLocale, message } from "../locale.ts";

let labels: Record<string, string> | undefined;
let labelLocale: string | undefined;
let notify: (() => void) | undefined;
const track = createSubscriber((update) => {
  notify = update;
  return () => {
    notify = undefined;
  };
});

export function setSetupLabels(value: typeof labels) {
  labels = value;
  labelLocale = activeLocale();
  notify?.();
}

export function setupLabel(key: string, fallback: string, values: Record<string, string> = {}) {
  track();
  const builtinKey = `app.nextSetup.${key}`;
  const builtin = message(builtinKey);
  const template =
    (labelLocale === activeLocale() ? labels?.[key] : undefined) ?? (builtin === builtinKey ? fallback : builtin);
  return template.replace(/%\{(\w+)\}/g, (text: string, name: string) => values[name] ?? text);
}

export function setupPersistenceError(error: string | undefined): string {
  switch (error) {
    case "setupBundleChanged":
      return message("app.setup.bundleChanged");
    case "bundleStateStale":
      return message("app.bundle.stateStale");
    default:
      return error ?? "";
  }
}
