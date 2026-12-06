import { message as uiText } from "../locale.ts";
import type { Description } from "./api.ts";
import { formText } from "./form-text.ts";
import { isVariantInput, type PickedSource, type SourceRule } from "./multi-sources.ts";
import { forceOffline, nonLocalFields } from "./offline-preflight.ts";
import { normalizeRecipeParams, recipeErrors, regionErrors, trioErrors, type RegionMode } from "./recipes.ts";
import { collectParams, type Draft, type Params } from "./schema.ts";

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
  trioCount: number;
  repair: string | null;
  sourcePerson?: string;
}

export interface ToolValidation {
  params: Params;
  problems: Record<string, string>;
  entered: boolean;
}

export function activeToolDrafts(ctx: ToolValidationContext): Record<string, Draft> {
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
  delete values.region;
  if (ctx.regionGene) delete values.gene;
  if (ctx.hasPanelScope) delete values.bed;
  if (ctx.regionMode === "bed") values.bed = ctx.drafts.bed ?? "";
  else if (ctx.regionMode === "gene") values.gene = ctx.drafts.gene ?? "";
  else if (ctx.regionMode !== "whole") values.region = ctx.regionValue ?? "";
  return values;
}

export function prepareToolCheck(ctx: ToolValidationContext): ToolValidation {
  const values = activeToolDrafts(ctx);
  const validated = collectParams(ctx.details.params, values);
  forceOffline(ctx.op, ctx.details.params, validated.params);
  normalizeRecipeParams(ctx.op, validated.params);
  if (ctx.requirePair) validated.params.require_pair = true;
  const problems = {
    ...validated.errors,
    ...nonLocalFields(ctx.details.params, validated.params),
    ...recipeErrors(ctx.op, ctx.slug, ctx.details.params, values, { aadr2mInstalled: ctx.aadr2mInstalled }),
    ...(ctx.regionChooser ? regionErrors(ctx.regionMode, values) : {}),
    ...(ctx.trioCount === 3 ? trioErrors(values) : {}),
  };
  if (ctx.modeValue && !values[ctx.modeValue]) problems[ctx.modeValue] = uiText("next.recipe.chooseScore");
  if (ctx.hasMate && ctx.paired && !values.r2) problems.r2 = uiText("next.recipe.chooseMate");
  if (
    (ctx.op === "vcf/bgzf" || ctx.op === "vcf/sort") &&
    ctx.repair &&
    values.new_copy !== true &&
    !validated.params.output
  ) {
    problems.output = formText.chooseANewOutputFileFor;
  }
  const jointVcf = ctx.requirePair && ctx.multiSelected.length === 1 && isVariantInput(ctx.multiSelected[0].path);
  if (ctx.multi && ctx.multiSelected.length < ctx.multi.minimum && !jointVcf) {
    if (ctx.multi.primary) delete problems[ctx.multi.primary];
    problems[ctx.multi.field] =
      ctx.op === "qc/relate"
        ? formText.selectAtLeastTwoSamplesOr
        : ctx.multi.minimum === 1
          ? formText.selectAtLeastOneFileOr
          : formText.selectAtLeastTwoFiles;
  }
  if (
    ctx.op === "analyze/comprehensive" &&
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
