import { microarrayResourceError } from "../guided/microarray-formats.ts";
import type { Library } from "../library.ts";
import { formatList, message as uiText } from "../locale.ts";
import type { Description } from "./api.ts";
import { compatibleFile, libraryChoices, sourcePath } from "./context.ts";
import { formText } from "./form-text.ts";
import { isVariantInput, type PickedSource, type SourceRule } from "./multi-sources.ts";
import { forceOffline, nonLocalFields } from "./offline-preflight.ts";
import type { Recipe } from "./recipe-types.ts";
import {
  normalizeRecipeParams,
  recipeErrors,
  regionErrors,
  trioErrors,
  type PresentedField,
  type RegionMode,
} from "./recipes.ts";
import {
  collectParams,
  effectiveToolSchema,
  fieldType,
  incompatibleInputs,
  type Draft,
  type Field,
  type Params,
} from "./schema.ts";
import { yfullOutputPreview } from "./yfull-recipe.ts";

export interface DraftUpdateContext {
  op: string;
  name: string;
  value: Draft;
  drafts: Record<string, Draft>;
  errors: Record<string, string>;
  sourceRoles?: Readonly<Record<string, unknown>>;
  operation?: Description;
  modeOptions?: readonly { value: string }[];
  rows: readonly PresentedField[];
}

export function applyToolDraftUpdate(ctx: DraftUpdateContext): string | undefined {
  const { op, name, value, drafts, errors } = ctx;
  let notice: string | undefined;
  if (ctx.sourceRoles && Object.hasOwn(ctx.sourceRoles, name) && drafts[name] !== value) {
    const sampleField = `${name}_sample`;
    if (ctx.operation && Object.hasOwn(ctx.operation.params.properties, sampleField)) {
      drafts[sampleField] = "";
      delete errors[sampleField];
    }
  }
  if (
    op === "annotate/chain" &&
    name === "annotations" &&
    typeof value === "string" &&
    !value.split(",").includes("gtex") &&
    drafts.pairs
  ) {
    drafts.pairs = "";
    delete errors.pairs;
  }
  if (op === "reads/align" && name === "r1" && drafts.r1 && drafts.r1 !== value && drafts.r2) {
    drafts.r2 = "";
    delete errors.r2;
    notice = formText.readWasClearedWhenYouChanged;
  }
  if (
    ctx.operation &&
    !ctx.modeOptions?.some((option) => option.value === name) &&
    (value === true || (typeof value === "string" && value.trim()))
  ) {
    const incompatible = incompatibleInputs(ctx.operation.params, name);
    if (incompatible.length) {
      const cleared = incompatible.flatMap((fieldName) => {
        const field = ctx.rows.find((row) => row.name === fieldName);
        return field && drafts[fieldName] ? [field] : [];
      });
      for (const field of cleared) {
        drafts[field.name] = "";
        delete errors[field.name];
      }
      if (cleared.length) {
        const label = ctx.rows.find((field) => field.name === name)?.label ?? name;
        notice = uiText("next.tools.form.cleared", {
          fields: formatList(cleared.map((field) => field.label)),
          label,
        });
      }
    }
  }
  const previousValue = drafts[name];
  drafts[name] = value;
  delete errors[name];
  if (op === "reads/convert") {
    if (name === "to" && previousValue !== value) {
      // Never carry input FASTQ paths (to="ubam") into output FASTQ destinations (to="fastq") or vice versa.
      drafts.r1 = "";
      drafts.r2 = "";
      delete errors.r1;
      delete errors.r2;
    } else if (drafts.to === "ubam" && typeof value === "string" && value.trim()) {
      const clear = name === "input" ? ["r1", "r2"] : name === "r1" ? ["input", "ref"] : [];
      for (const fieldName of clear) {
        drafts[fieldName] = "";
        delete errors[fieldName];
      }
    }
  }
  if (op === "reads/extract") {
    if (name === "literal_region") {
      delete errors.region;
      delete errors.gene;
    } else if (name === "region" || name === "gene") {
      delete errors.literal_region;
    }
  }
  return notice;
}

export interface ToolValidationContext {
  op: string;
  slug: string;
  details: Description;
  drafts: Record<string, Draft>;
  inactive: readonly string[];
  hasMate: boolean;
  paired: boolean;
  modeOptions?: readonly { value: string }[];
  modeValue?: string;
  multi?: SourceRule;
  multiSelected: readonly PickedSource[];
  familyOption: boolean;
  useLibraryPed: boolean;
  familyRecords: readonly string[];
  regionChooser: boolean;
  regionGene: boolean;
  hasPanelScope: boolean;
  regionMode: RegionMode;
  regionValue?: Draft;
  requirePair: boolean;
  aadr2mInstalled: boolean;
  aadrCheckFailed?: boolean;
  trioCount: number;
  repair: string | null;
  sourcePerson?: string;
}

export interface ToolValidation {
  params: Params;
  problems: Record<string, string>;
  entered: boolean;
}

function stableCheckValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stableCheckValue);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([key, entry]) => [key, stableCheckValue(entry)])
    );
  }
  return value;
}

/** Semantic key for preflight deduplication so unrelated library refreshes keep checked state intact. */
export function toolCheckKey(candidate: Pick<ToolValidation, "params" | "problems">): string {
  return JSON.stringify([stableCheckValue(candidate.params), stableCheckValue(candidate.problems)]);
}

/** The fields of ToolValidationContext that decide which drafts are active. */
export type ActiveDraftContext = Pick<
  ToolValidationContext,
  | "drafts"
  | "inactive"
  | "hasMate"
  | "paired"
  | "modeOptions"
  | "modeValue"
  | "multi"
  | "multiSelected"
  | "familyOption"
  | "useLibraryPed"
  | "familyRecords"
  | "regionChooser"
  | "regionGene"
  | "hasPanelScope"
  | "regionMode"
  | "regionValue"
>;

export function activeToolDrafts(ctx: ActiveDraftContext): Record<string, Draft> {
  const values = Object.fromEntries(Object.entries(ctx.drafts).filter(([name]) => !ctx.inactive.includes(name)));
  if (ctx.hasMate && !ctx.paired) delete values.r2;
  for (const { value } of ctx.modeOptions ?? []) if (value !== ctx.modeValue) delete values[value];
  if (ctx.multi) {
    const paths = ctx.multiSelected.map(({ path }) => path);
    if (ctx.multi.primary) values[ctx.multi.primary] = paths.shift() ?? "";
    values[ctx.multi.field] = paths.join("\n");
  }
  if (ctx.familyOption && ctx.useLibraryPed) {
    delete values.ped;
    values.pedigree_records = ctx.familyRecords.join("\n");
  }
  if (!ctx.regionChooser) return values;
  if (typeof values.literal_region === "string" && !values.literal_region.trim()) delete values.literal_region;
  const literalRegion = typeof values.literal_region === "string" && Boolean(values.literal_region.trim());
  delete values.region;
  if (ctx.regionGene) delete values.gene;
  if (ctx.hasPanelScope) delete values.bed;
  if (ctx.regionMode === "bed") {
    const bed = typeof ctx.drafts.bed === "string" ? ctx.drafts.bed : "";
    if (bed.trim() || !literalRegion) values.bed = bed;
  } else if (ctx.regionMode === "gene") {
    const gene = typeof ctx.drafts.gene === "string" ? ctx.drafts.gene : "";
    if (gene.trim() || !literalRegion) values.gene = gene;
  } else if (ctx.regionMode !== "whole") {
    const region = typeof ctx.regionValue === "string" ? ctx.regionValue : "";
    if (region.trim() || !literalRegion) values.region = region;
  }
  return values;
}

export function prepareToolCheck(ctx: ToolValidationContext): ToolValidation {
  const values = activeToolDrafts(ctx);
  const effectiveSchema = effectiveToolSchema(ctx.op, ctx.details.params, values);
  const validated = collectParams(effectiveSchema, values, ctx.op);
  forceOffline(ctx.op, effectiveSchema, validated.params);
  normalizeRecipeParams(ctx.op, validated.params);
  if (ctx.requirePair) validated.params.require_pair = true;
  const problems = {
    ...validated.errors,
    ...nonLocalFields(effectiveSchema, validated.params),
    ...recipeErrors(ctx.op, ctx.slug, effectiveSchema, values, {
      aadr2mInstalled: ctx.aadr2mInstalled,
      checkFailed: ctx.aadrCheckFailed,
    }),
    ...(ctx.regionChooser ? regionErrors(ctx.regionMode, values) : {}),
    ...(ctx.op === "vcf/trio" && ctx.trioCount === 3 ? trioErrors(values) : {}),
  };
  if (ctx.modeValue && !values[ctx.modeValue]) problems[ctx.modeValue] = uiText("next.recipe.chooseScore");
  if (ctx.hasMate && ctx.paired && !values.r2) problems.r2 = uiText("next.recipe.chooseMate");
  if (
    (ctx.op === "vcf/compress" || ctx.op === "vcf/sort") &&
    ctx.repair &&
    values.new_copy !== true &&
    !validated.params.output
  ) {
    problems.output = formText.chooseANewOutputFileFor;
  }
  const singleMulti = ctx.multiSelected.length === 1 ? ctx.multiSelected[0] : undefined;
  const jointVcf = Boolean(ctx.requirePair && singleMulti && isVariantInput(singleMulti.path));
  if (ctx.multi && ctx.multiSelected.length < ctx.multi.minimum && !jointVcf) {
    if (ctx.multi.primary) delete problems[ctx.multi.primary];
    problems[ctx.multi.field] =
      ctx.op === "ancestry/relate"
        ? formText.selectAtLeastTwoSamplesOr
        : ctx.multi.minimum === 1
          ? formText.selectAtLeastOneFileOr
          : formText.selectAtLeastTwoFiles;
  }
  if (
    ctx.op === "workflow/run" &&
    ctx.multi &&
    ctx.sourcePerson &&
    ctx.multiSelected.some((entry) => entry.person && entry.person.id !== ctx.sourcePerson)
  ) {
    problems[ctx.multi.field] = formText.chooseVariantCallsFromTheSame;
  }
  return {
    params: validated.params,
    problems,
    entered: Object.values(values).some((value) => typeof value === "boolean" || Boolean(value.trim())),
  };
}

export function savedToolProblems(
  op: string,
  validation: ToolValidation | undefined,
  pendingParams: Params | undefined,
  aadr2mInstalled: boolean,
  checkFailed = false
): Record<string, string> {
  const problems: Record<string, string> = { ...(validation?.problems ?? {}) };
  if (op === "microarray/make" && pendingParams) {
    const formatProblem = microarrayResourceError(pendingParams.formats, { aadr2mInstalled, checkFailed });
    if (formatProblem) problems.formats = formatProblem;
  }
  return problems;
}

export function toolLibraryChoices(
  library: Library | undefined,
  person: string | null,
  primary: readonly Field[],
  op: string,
  slug?: string
) {
  return libraryChoices(library, person).flatMap((entry) => {
    const field = primary.find(({ name }) => compatibleFile(entry.file, op, name, slug));
    const path = sourcePath(entry.file);
    if (!field || !path) return [];
    const array = fieldType(field.schema) === "array";
    return array && /[\r\n]/.test(path) ? [] : [{ ...entry, field: field.name, path, array }];
  });
}

export function selectedToolSources<T extends { field: string; path: string; array: boolean }>(
  choices: readonly T[],
  drafts: Record<string, Draft>
): T[] {
  return choices.filter(({ field, path, array }) =>
    array
      ? String(drafts[field] ?? "")
          .split(/\r?\n/)
          .includes(path)
      : drafts[field] === path
  );
}

export function toolRegionState(
  rows: readonly PresentedField[],
  recipe: Recipe | undefined,
  drafts: Record<string, Draft>,
  selectedRegion: RegionMode | undefined,
  chromosomeDraft: string
) {
  const regionChooser = rows.some(
    (field) => field.name === "region" && !field.advanced && !field.required && fieldType(field.schema) === "string"
  );
  const regionGene =
    regionChooser &&
    rows.some(
      (field) => field.name === "gene" && !field.advanced && !field.required && fieldType(field.schema) === "string"
    );
  const panelScope =
    regionChooser && recipe?.bedScope ? rows.find((field) => field.name === "bed" && !field.advanced) : undefined;
  const allowWhole = recipe?.wholeRegion !== false;
  const regionMode: RegionMode =
    selectedRegion ??
    (panelScope && drafts.bed
      ? "bed"
      : drafts.gene && regionGene
        ? "gene"
        : drafts.region || !allowWhole
          ? "coordinates"
          : "whole");
  const regionValue =
    regionMode === "chromosomes" ? chromosomeDraft : regionMode === "gene" ? drafts.gene : drafts.region;
  return { regionChooser, regionGene, panelScope, allowWhole, regionMode, regionValue };
}

export function toolOutputPreview(op: string, recipe: Recipe | undefined, drafts: Record<string, Draft>): string {
  return (
    (op === "reads/extract" && drafts.region === "ymt"
      ? yfullOutputPreview({ ...drafts, t2t: drafts.t2t === true })
      : (recipe?.output ?? formText.operationOutput)) +
    (drafts.reference_evidence !== "gvcf"
      ? ""
      : op === "call/all"
        ? " · SNPs and indels in a gVCF"
        : " · reference evidence (gVCF)")
  );
}
