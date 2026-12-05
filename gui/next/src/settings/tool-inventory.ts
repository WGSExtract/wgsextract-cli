import type { Tool } from "./api.ts";
import { setupLabel } from "./setup-labels.ts";

export function inventoryGroups(tools: Tool[]) {
  const groups = new Map<string, { id: string; environment?: string; tools: Tool[]; install?: Tool; remove?: Tool }>();
  for (const tool of tools) {
    const { name, environment, canInstall, canUninstall } = tool;
    if (tool.group !== "optional") continue;
    const pixi = environment === "jartools" ? undefined : environment;
    const id = pixi ? `pixi:${pixi}` : `tool:${name}`;
    const group = groups.get(id) ?? { id, environment: pixi, tools: [] };
    group.tools.push(tool);
    if (environment && /^[\w.-]+$/.test(name)) {
      if (canInstall) group.install ??= tool;
      if (canUninstall) group.remove ??= tool;
    }
    groups.set(id, group);
  }
  return [...groups.values()];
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
