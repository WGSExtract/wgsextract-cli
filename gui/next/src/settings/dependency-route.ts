import type { Diagnostic } from "../tools/api.ts";
import { programsRoute } from "../references/routes.ts";
import { canonicalizeRoute } from "../router.ts";
import { settingsText as t } from "./strings.ts";

const toolName = /^[A-Za-z0-9][\w.-]{0,47}$/;
const taskRoute =
  /^(?:tools\/[a-z0-9-]+(?:\/[^/?#]+){0,2}|(?:ancestry|convert|dna-test)(?:\/[^/?#]+){0,2})(?:\?[^#]*)?$/;
export const toolSettingsRoute = programsRoute;

function isTaskReturnRoute(from: string | null): from is string {
  if (!from || !taskRoute.test(from)) return false;
  const path = from.split("?")[0];
  return path !== programsRoute;
}

export function isToolSettingsRoute(fragment: string) {
  return fragment.split("?")[0] === toolSettingsRoute;
}

export const dependencyRecheck = "wgse:dependency-recheck";
export function onDependencyRecheck(signal: AbortSignal, refresh: () => void) {
  window.addEventListener(dependencyRecheck, refresh, { signal });
}

export function dependencyTarget(diagnostic: Diagnostic, from: string) {
  if (
    diagnostic.code !== "tool_missing" ||
    diagnostic.severity !== "error" ||
    !diagnostic.tool ||
    !toolName.test(diagnostic.tool) ||
    !isTaskReturnRoute(from)
  )
    return;
  const canonicalFrom = canonicalizeRoute(from) ?? from;
  const search = new URLSearchParams({ tool: diagnostic.tool, from: canonicalFrom });
  return { href: `/next/${toolSettingsRoute}?${search}`, label: t.dependencySetup(diagnostic.tool) };
}

export function dependencyLocation(fragment: string) {
  const query = fragment.indexOf("?");
  if (query < 0 || ![toolSettingsRoute, "setup"].includes(fragment.slice(0, query))) return;
  const search = new URLSearchParams(fragment.slice(query + 1));
  const tool = search.get("tool");
  const from = search.get("from");
  if (!tool || !toolName.test(tool)) return;
  return { tool, from: isTaskReturnRoute(from) ? from : undefined };
}
