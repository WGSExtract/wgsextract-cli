import type { Tool } from "./api.ts";

export function lifecycleActions(tools: Tool[]) {
  const groups = new Map<string, { install?: Tool; remove?: string }>();
  for (const tool of tools) {
    const { name, environment, canInstall, canUninstall } = tool;
    if (!environment || (!canInstall && !canUninstall) || !/^[\w.-]+$/.test(name)) continue;
    const key = environment === "jartools" ? name : environment;
    const entry = groups.get(key) ?? {};
    if (canInstall) entry.install ??= tool;
    if (canUninstall) entry.remove ??= name;
    groups.set(key, entry);
  }
  return [...groups];
}
