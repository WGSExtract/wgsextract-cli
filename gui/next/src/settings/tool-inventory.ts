import type { Tool } from "./api.ts";

export function lifecycleActions(tools: Tool[]) {
  const groups = new Map<string, { install?: string; remove?: string }>();
  for (const { name, environment, canInstall, canUninstall } of tools) {
    if (!environment || (!canInstall && !canUninstall) || !/^[\w.-]+$/.test(name)) continue;
    const key = environment === "jartools" ? name : environment;
    const entry = groups.get(key) ?? {};
    if (canInstall) entry.install ??= name;
    if (canUninstall) entry.remove ??= name;
    groups.set(key, entry);
  }
  return [...groups];
}
