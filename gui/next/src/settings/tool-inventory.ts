import type { Tool } from "./api.ts";
import { setupLabel } from "./setup-labels.ts";

export function lifecycleActions(tools: Tool[]) {
  const groups = new Map<string, { install?: Tool; remove?: Tool }>();
  for (const tool of tools) {
    const { name, environment, canInstall, canUninstall } = tool;
    if (tool.group !== "optional" || !environment || (!canInstall && !canUninstall) || !/^[\w.-]+$/.test(name))
      continue;
    const key = environment === "jartools" ? name : environment;
    const entry = groups.get(key) ?? {};
    if (canInstall) entry.install ??= tool;
    if (canUninstall) entry.remove ??= tool;
    groups.set(key, entry);
  }
  return [...groups];
}

export function downloadSource(tool: Tool) {
  if (tool.environment !== "jartools") {
    return tool.environment
      ? {
          what: setupLabel("pixiEnvironment", "the locked %{environment} Pixi environment", {
            environment: tool.environment,
          }),
          from: "conda-forge, Bioconda, GitHub, PyPI",
        }
      : undefined;
  }
  const from =
    tool.name === "dorado"
      ? "Oxford Nanopore Technologies (cdn.oxfordnanoportal.com)"
      : tool.name === "plink2"
        ? "PLINK (s3.amazonaws.com)"
        : tool.name === "discvrseq"
          ? "GitHub (BimberLab/DISCVRSeq)"
          : undefined;
  return from && { what: setupLabel("pinnedRelease", "the pinned %{tool} release", { tool: tool.name }), from };
}
