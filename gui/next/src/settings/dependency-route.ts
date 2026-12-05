import type { Diagnostic } from "../tools/api.ts";
import { settingsText as t } from "./strings.ts";

const toolName = /^[A-Za-z0-9][\w.-]{0,47}$/;
const taskRoute = /^(?:tools\/[a-z0-9-]+|(?:ancestry|convert|dna-test)(?:\/[^/?#]+){0,2})(?:\?[^#]*)?$/;
export const dependencyRecheck = "wgse:dependency-recheck";
export function onDependencyRecheck(signal: AbortSignal, refresh: () => void) {
  window.addEventListener(dependencyRecheck, refresh, { signal });
}

export function dependencyTarget(diagnostic: Diagnostic, from: string) {
  if (
    diagnostic.code !== "missing_dependency" ||
    diagnostic.severity !== "error" ||
    !diagnostic.tool ||
    !toolName.test(diagnostic.tool) ||
    !taskRoute.test(from)
  )
    return;
  const search = new URLSearchParams({ tool: diagnostic.tool, from });
  return { href: `#setup?${search}`, label: t.dependencySetup(diagnostic.tool) };
}

export function dependencyLocation(fragment: string) {
  if (!fragment.startsWith("setup?")) return;
  const search = new URLSearchParams(fragment.slice(6));
  const tool = search.get("tool");
  const from = search.get("from");
  if (!tool || !toolName.test(tool)) return;
  return { tool, from: from && taskRoute.test(from) ? from : undefined };
}
