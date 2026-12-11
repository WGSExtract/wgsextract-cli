import { localPathProblem } from "../guided/operations.ts";
import type { GenomeFile, Library } from "../library.ts";
import { message } from "../locale.ts";
import { ApiError, type Diagnostic, type Estimate } from "./api.ts";
import { sourcePath } from "./context.ts";
import { formText } from "./form-text.ts";
import type { PickedSource } from "./multi-sources.ts";
import { fieldLabel } from "./recipe-copy.ts";
import { fieldType, groupedFields, pathField, type Draft, type InputSchema, type Params } from "./schema.ts";

export interface OnlineOnlyTarget {
  id: string;
  name: string;
}

export function onlineOnlyInputs(options: {
  op?: string;
  schema?: InputSchema;
  values: Record<string, Draft>;
  library?: Library;
  multi: readonly PickedSource[];
  diagnostics?: readonly Diagnostic[];
}): OnlineOnlyTarget[] {
  const { op, schema, values, library, multi, diagnostics } = options;
  const byPath = new Map<string, GenomeFile>();
  for (const file of [
    ...(library?.people.flatMap(({ files }) => files) ?? []),
    ...(library?.unassigned ?? []),
    ...(library?.unlisted ?? []),
  ]) {
    const path = sourcePath(file);
    if (path && !byPath.has(path)) byPath.set(path, file);
  }
  const result: OnlineOnlyTarget[] = [];
  const seen = new Set<string>();
  const add = (id: string, name: string) => {
    if (seen.has(id)) return;
    seen.add(id);
    result.push({ id, name });
  };
  const addFile = (file: GenomeFile | undefined) => {
    if (file?.status === "online_only") add(file.id, file.name);
  };
  if (schema) {
    for (const field of groupedFields(schema).flatMap(({ fields }) => fields)) {
      if (!pathField(field) || /^(?:outdir|output(?:_file)?)$/.test(field.name)) continue;
      const raw = values[field.name];
      if (typeof raw !== "string" || !raw.trim()) continue;
      const paths =
        fieldType(field.schema) === "array"
          ? raw
              .split(/\r?\n/)
              .map((line) => line.trim())
              .filter(Boolean)
          : [raw.trim()];
      for (const path of paths) addFile(byPath.get(path));
    }
  }
  for (const entry of multi) addFile(entry.file);
  for (const issue of diagnostics ?? []) {
    if (issue.code !== "input_online_only") continue;
    const matched = issue.path ? byPath.get(issue.path) : undefined;
    if (matched) {
      add(matched.id, matched.name);
    } else if (issue.path) {
      const name = issue.path.split(/[/\\]/).at(-1) || issue.path;
      add(`path:${issue.path}`, name);
    } else {
      const label = issue.field ? fieldLabel(issue.field, op) : message("next.tools.unknownField");
      add(`diag:${issue.field ?? issue.code}:${issue.message}`, label);
    }
  }
  return result;
}

/** What the person confirmed in the online-only dialog. */
export interface OnlineOnlyConfirmation {
  /** The online-only file IDs the dialog named. */
  files: string;
  /** The estimate digest the dialog showed; absent when the person confirmed before any estimate. */
  digest?: string;
}

export function onlineOnlyConfirmation(
  files: readonly Pick<OnlineOnlyTarget, "id">[],
  plan?: Pick<Estimate, "online_only_digest">
): OnlineOnlyConfirmation {
  return { files: files.map(({ id }) => id).join(","), digest: plan?.online_only_digest };
}

/**
 * Returns the confirmation that covers this plan, or nothing when the person must be asked. Once the estimate
 * has a digest, only that confirmed digest covers it: reference names alone can't tell a re-estimate that swaps
 * /one/manifest.json for /two/manifest.json. A confirmation given for other plans carries forward only when the
 * estimate names exactly those files and no unconfirmed references, so its digest binds only what the person saw.
 */
export function coveringOnlineOnlyConfirmation(
  files: readonly Pick<OnlineOnlyTarget, "id">[],
  plan: Pick<Estimate, "online_only_digest" | "online_only_references"> | undefined,
  confirmed: OnlineOnlyConfirmation | undefined
): OnlineOnlyConfirmation | undefined {
  if (!files.length || !confirmed) return;
  const current = onlineOnlyConfirmation(files, plan);
  if (confirmed.files !== current.files) return;
  if (!current.digest || confirmed.digest === current.digest || !plan?.online_only_references?.length) return current;
}

export function forceOffline(op: string, schema: InputSchema, params: Params) {
  if (Object.hasOwn(schema.properties, "network")) params.network = "off";
  if (Object.hasOwn(schema.properties, "allow_large_download")) params.allow_large_download = false;
  if (Object.hasOwn(schema.properties, "download")) params.download = false;
  if (op === "health/acmg" && schema.properties.site_data?.enum?.includes("library") && params.site_data !== "auto")
    params.site_data = "library";
}

export function nonLocalFields(schema: InputSchema, params: Params) {
  return Object.fromEntries(
    groupedFields(schema)
      .flatMap(({ fields }) => fields)
      .filter(pathField)
      .flatMap(({ name }) => {
        const problem = [params[name]]
          .flat()
          .map((path) => (typeof path === "string" ? localPathProblem(path) : undefined))
          .find((problem) => problem !== undefined);
        if (problem === "parentComponent") return [[name, message("next.recipe.directPathOnly")]];
        if (problem === "notLocal") return [[name, message("next.recipe.localPathsOnly")]];
        return [];
      })
  );
}

export function preflightFailure(error: unknown): { diagnostic?: ApiError; message: string } {
  if (!(error instanceof ApiError)) return { message: formText.couldNotCheckTheseSettingsTry };
  if (error.status === 404) return { message: formText.thisServerDoesNotOfferPreflight };
  return { diagnostic: error, message: "" };
}
