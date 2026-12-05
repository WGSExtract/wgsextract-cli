import { createSubscriber } from "svelte/reactivity";

let labels: Record<string, string> | undefined;
let notify: (() => void) | undefined;
const track = createSubscriber((update) => {
  notify = update;
  return () => {
    notify = undefined;
  };
});

export function setSetupLabels(value: typeof labels) {
  labels = value;
  notify?.();
}

export function setupLabel(key: string, fallback: string, values: Record<string, string> = {}) {
  track();
  return (labels?.[key] ?? fallback).replace(/%\{(\w+)\}/g, (text: string, name: string) => values[name] ?? text);
}
