import { matchesKeywordQuery, sortTableRows, type SortColumn, type TableSort } from "../components/table-sort.ts";
import type { Tool } from "./api.ts";
import { setupLabel } from "./setup-labels.ts";
import { settingsText as t } from "./strings.ts";

export type ToolFilter = "all" | "installed" | "not-installed";
export type ToolSortColumn = "name" | "status" | "version";

export type ToolGroup = {
  id: string;
  environment?: string;
  tools: Tool[];
  install?: Tool;
  remove?: Tool;
};

const validToolName = /^[\w.-]+$/;

export function inventoryGroups(tools: Tool[]): ToolGroup[] {
  const groups = new Map<string, ToolGroup>();
  for (const tool of tools) {
    const { name, environment, canInstall, canUninstall } = tool;
    if (tool.group !== "optional") continue;
    const pixi = environment === "jartools" ? undefined : environment;
    const id = pixi ? `pixi:${pixi}` : `tool:${name}`;
    const group = groups.get(id) ?? { id, environment: pixi, tools: [] };
    group.tools.push(tool);
    if (environment && validToolName.test(name)) {
      if (canInstall) group.install ??= tool;
      if (canUninstall) group.remove ??= tool;
    }
    groups.set(id, group);
  }
  return [...groups.values()];
}

export function sortedToolInstall(tool: Tool, group: ToolGroup | undefined, requested?: string): Tool | undefined {
  if (!group) return undefined;
  const shared = group.tools.length > 1 && Boolean(group.environment);
  if (shared && tool.name === requested) {
    return tool.canInstall && validToolName.test(tool.name) ? tool : undefined;
  }
  return group.install;
}

export function matchesToolFilter(tool: Tool, filter: ToolFilter, query: string): boolean {
  if (filter !== "all" && (filter === "installed") !== (tool.status === "installed")) return false;
  return matchesKeywordQuery(
    [tool.name, tool.group, tool.environment, tool.status, t.toolStatuses[tool.status], tool.version, tool.note],
    query
  );
}

const toolSortColumns: readonly SortColumn<Tool, ToolSortColumn>[] = [
  { id: "name", label: "name", value: (tool) => tool.name },
  { id: "status", label: "status", value: (tool) => t.toolStatuses[tool.status], tieBreak: (tool) => tool.name },
  { id: "version", label: "version", value: (tool) => tool.version ?? null, tieBreak: (tool) => tool.name },
];

export function sortTools(tools: readonly Tool[], sort: TableSort<ToolSortColumn> | null, locale?: string): Tool[] {
  return sortTableRows(tools, toolSortColumns, sort, locale);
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
