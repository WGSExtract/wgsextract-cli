import { message } from "../locale.ts";
import type { Description } from "./api.ts";
import type { FieldSchema, Params } from "./schema.ts";

export interface DestructiveTarget {
  label: string;
  value: string;
}

export interface DestructiveRemovalPlan {
  title: string;
  lead: string;
  targets: DestructiveTarget[];
  itemsLabel: string;
  items: string[];
  codeItems: boolean;
  note: string;
  cancelLabel: string;
  confirmLabel: string;
}

const IGNORED_GENERIC_PARAMS = new Set(["network", "allow_large_download", "dry_run", "threads"]);

export function needsDestructiveConfirmation(
  operation: Pick<Description, "destructive"> | undefined,
  dryRun = false
): boolean {
  return !dryRun && operation?.destructive === true;
}

function fileName(path: string): string {
  const parts = path.split(/[/\\]/);
  return parts.at(-1) || path;
}

function replaceLastExtension(name: string, ext: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? `${name.slice(0, dot)}${ext}` : `${name}${ext}`;
}

function stringParam(value: Params[string] | undefined): string {
  return typeof value === "string" ? value.trim() : "";
}

function fieldLabel(key: string, schema: FieldSchema | undefined): string {
  if (schema?.["x-ui-label-key"]) return message(schema["x-ui-label-key"]);
  if (schema?.["x-ui-label"]) return schema["x-ui-label"];
  return key.replace(/^./, (char) => char.toUpperCase()).replaceAll("_", " ");
}

function isPathSchema(schema: FieldSchema | undefined): boolean {
  return schema?.format === "path" || schema?.items?.format === "path";
}

function pathTargetLabel(key: string, schema: FieldSchema | undefined): string {
  const kind = schema?.["x-ui-path-kind"] ?? schema?.items?.["x-ui-path-kind"];
  if (kind === "directory" || key === "workspace" || key === "outdir") {
    return message("next.tools.confirm.selectedFolder");
  }
  if (kind === "file" || key === "input" || key === "vcf_input") {
    return message("next.tools.confirm.selectedFile");
  }
  return fieldLabel(key, schema);
}

/**
 * Candidate index filenames removed by `bam/unindex`, matching
 * `run_unindex` + `alignment_sidecars` in Python.
 */
export function alignmentIndexFiles(path: string): string[] {
  const name = fileName(path);
  const lower = name.toLowerCase();
  const sidecarSuffixes = lower.endsWith(".bam")
    ? [".bai", ".csi"]
    : lower.endsWith(".cram")
      ? [".crai"]
      : [".bai", ".crai", ".csi"];
  const candidates = [
    ...sidecarSuffixes.flatMap((ext) => [name + ext, replaceLastExtension(name, ext)]),
    ...[".bai", ".crai", ".csi"].map((ext) => name + ext),
  ];
  return [...new Set(candidates.filter((candidate) => candidate !== name))];
}

/**
 * Candidate index filenames removed by `vcf/unindex`, matching
 * `_index_files` in `commands/vcf/index_files.py`.
 */
export function variantIndexFiles(path: string): string[] {
  const name = fileName(path);
  const suffixes = [".tbi", ".csi"];
  const candidates = [...suffixes.map((ext) => name + ext), ...suffixes.map((ext) => replaceLastExtension(name, ext))];
  return [...new Set(candidates.filter((candidate) => candidate !== name))];
}

function genericTargetsAndItems(operation: Description, params: Params, fallbackItem: string) {
  const targets: DestructiveTarget[] = [];
  const items: string[] = [];
  for (const [key, value] of Object.entries(params)) {
    const schema = operation.params.properties[key];
    if (isPathSchema(schema)) {
      const label = pathTargetLabel(key, schema);
      const values = Array.isArray(value) ? value.map(String) : [String(value)];
      for (const entry of values) {
        if (entry.trim()) targets.push({ label, value: entry });
      }
      continue;
    }
    if (IGNORED_GENERIC_PARAMS.has(key)) continue;
    if (value === true) {
      items.push(fieldLabel(key, schema));
    } else if (typeof value === "string" && value.trim()) {
      items.push(`${fieldLabel(key, schema)}: ${value.trim()}`);
    } else if (typeof value === "number") {
      items.push(`${fieldLabel(key, schema)}: ${value}`);
    } else if (Array.isArray(value) && value.length) {
      items.push(`${fieldLabel(key, schema)}: ${value.map(String).join(", ")}`);
    }
  }
  return { targets, items: items.length ? items : [fallbackItem] };
}

export function buildDestructivePlan(operation: Description, params: Params, action?: string): DestructiveRemovalPlan {
  const confirmLabel = action || message("next.tools.confirm.confirmAction");
  const title = message("next.tools.confirm.title", { action: confirmLabel });
  const cancelLabel = message("next.tools.confirm.cancel");
  const itemsLabel = message("next.tools.confirm.willRemove");

  if (operation.op === "bam/unindex") {
    const input = stringParam(params.input);
    return {
      title,
      lead: message("next.tools.confirm.alignmentIndexesLead"),
      targets: input ? [{ label: message("next.tools.confirm.selectedFile"), value: input }] : [],
      itemsLabel,
      items: input ? alignmentIndexFiles(input) : [".bai", ".crai", ".csi"],
      codeItems: true,
      note: message("next.tools.confirm.alignmentIndexesNote"),
      cancelLabel,
      confirmLabel,
    };
  }

  if (operation.op === "vcf/unindex") {
    const input = stringParam(params.vcf_input) || stringParam(params.input);
    return {
      title,
      lead: message("next.tools.confirm.variantIndexesLead"),
      targets: input ? [{ label: message("next.tools.confirm.selectedFile"), value: input }] : [],
      itemsLabel,
      items: input ? variantIndexFiles(input) : [".tbi", ".csi"],
      codeItems: true,
      note: message("next.tools.confirm.variantIndexesNote"),
      cancelLabel,
      confirmLabel,
    };
  }

  if (operation.op === "sample/unset") {
    const input = stringParam(params.input);
    const workspace = stringParam(params.workspace);
    const targets: DestructiveTarget[] = [];
    if (input) targets.push({ label: message("next.tools.confirm.selectedFile"), value: input });
    if (workspace) targets.push({ label: message("next.tools.confirm.selectedFolder"), value: workspace });
    const items: string[] = [];
    if (params.sex === true) items.push(message("next.tools.confirm.sexOverride"));
    if (params.platform === true) items.push(message("next.tools.confirm.platformOverride"));
    if (!items.length) items.push(message("next.tools.confirm.savedOverrides"));
    return {
      title,
      lead: input
        ? message("next.tools.confirm.sampleUnsetFileLead")
        : message("next.tools.confirm.sampleUnsetFolderLead"),
      targets,
      itemsLabel,
      items,
      codeItems: false,
      note: message("next.tools.confirm.sampleUnsetNote"),
      cancelLabel,
      confirmLabel,
    };
  }

  const { targets, items } = genericTargetsAndItems(operation, params, confirmLabel);
  return {
    title,
    lead: message("next.tools.confirm.genericLead"),
    targets,
    itemsLabel,
    items,
    codeItems: false,
    note: message("next.tools.confirm.genericNote"),
    cancelLabel,
    confirmLabel,
  };
}
