import { message } from "../locale.ts";
import type { Description } from "./api.ts";
import { choiceLabel, fieldLabel as schemaFieldLabel } from "./recipe-copy.ts";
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
  operation: Pick<Description, "destructive" | "params"> | undefined,
  dryRun = false,
  params?: Params
): boolean {
  if (dryRun || operation?.destructive !== true) return false;
  if (params && operation.params?.properties && Object.hasOwn(operation.params.properties, "delete")) {
    return params.delete === true;
  }
  return true;
}

function stringParam(value: Params[string] | undefined): string {
  return typeof value === "string" ? value.trim() : "";
}

function fieldLabel(key: string, op: string): string {
  return schemaFieldLabel(key, op);
}

function formatParamValue(value: string, schema: FieldSchema | undefined, field?: string, op?: string): string {
  const trimmed = value.trim();
  return schema?.enum?.includes(trimmed) ? choiceLabel(trimmed, { op, field }) : trimmed;
}

function isPathSchema(schema: FieldSchema | undefined): boolean {
  return schema?.format === "path" || schema?.items?.format === "path";
}

function pathTargetLabel(key: string, schema: FieldSchema | undefined, op: string): string {
  const kind = schema?.["x-ui-path-kind"] ?? schema?.items?.["x-ui-path-kind"];
  if (kind === "directory" || key === "workspace" || key === "outdir") {
    return message("next.tools.confirm.selectedFolder");
  }
  if (kind === "file" || key === "input" || key === "vcf_input") {
    return message("next.tools.confirm.selectedFile");
  }
  return fieldLabel(key, op);
}

function genericTargetsAndItems(operation: Description, params: Params, fallbackItem: string) {
  const targets: DestructiveTarget[] = [];
  const items: string[] = [];
  for (const [key, value] of Object.entries(params)) {
    const schema = operation.params.properties[key];
    if (isPathSchema(schema)) {
      const label = pathTargetLabel(key, schema, operation.op);
      const values = Array.isArray(value) ? value.map(String) : [String(value)];
      for (const entry of values) {
        if (entry.trim()) targets.push({ label, value: entry });
      }
      continue;
    }
    if (IGNORED_GENERIC_PARAMS.has(key)) continue;
    if (value === true) {
      items.push(fieldLabel(key, operation.op));
    } else if (typeof value === "string" && value.trim()) {
      items.push(`${fieldLabel(key, operation.op)}: ${formatParamValue(value, schema, key, operation.op)}`);
    } else if (typeof value === "number") {
      items.push(`${fieldLabel(key, operation.op)}: ${value}`);
    } else if (Array.isArray(value) && value.length) {
      items.push(
        `${fieldLabel(key, operation.op)}: ${value.map((entry) => formatParamValue(String(entry), schema?.items, key, operation.op)).join(", ")}`
      );
    }
  }
  return { targets, items: items.length ? items : [fallbackItem] };
}

export function buildDestructivePlan(
  operation: Description,
  params: Params,
  action?: string,
  removalTargets?: readonly string[]
): DestructiveRemovalPlan {
  const confirmLabel = action || message("next.tools.confirm.confirmAction");
  const title = message("next.tools.confirm.title", { action: confirmLabel });
  const cancelLabel = message("next.tools.confirm.cancel");
  const itemsLabel = message("next.tools.confirm.willRemove");
  const serverItems = removalTargets?.filter((item) => item.trim().length > 0);

  if (operation.op === "reads/unindex") {
    const input = stringParam(params.input);
    return {
      title,
      lead: message("next.tools.confirm.alignmentIndexesLead"),
      targets: input ? [{ label: message("next.tools.confirm.selectedFile"), value: input }] : [],
      itemsLabel,
      items: serverItems?.length ? [...serverItems] : [".bai", ".crai", ".csi"],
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
      items: serverItems?.length ? [...serverItems] : [".tbi", ".csi"],
      codeItems: true,
      note: message("next.tools.confirm.variantIndexesNote"),
      cancelLabel,
      confirmLabel,
    };
  }

  if (operation.op === "library/facts/unset") {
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
    items: serverItems?.length ? [...serverItems] : items,
    codeItems: Boolean(serverItems?.length),
    note: message("next.tools.confirm.genericNote"),
    cancelLabel,
    confirmLabel,
  };
}
