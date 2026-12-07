import { message } from "../locale.ts";
import type { Description } from "./api.ts";
import { formText } from "./form-text.ts";
import { isVariantInput, type PickedSource, type SourceRule } from "./multi-sources.ts";
import { forceOffline, nonLocalFields } from "./offline-preflight.ts";
import { validPgsIds } from "./ordered-values.ts";
import { recipeErrors, regionErrors, trioErrors, type RegionMode } from "./recipes.ts";
import { collectParams, type Draft } from "./schema.ts";

export interface ToolCheckContext {
  op: string;
  slug: string;
  details: Description;
  values: Record<string, Draft>;
  requirePair: boolean;
  regionChooser: boolean;
  regionMode: RegionMode;
  trioCount: number;
  modeValue: string | undefined;
  pairedMate: boolean;
  repair: string | null;
  multi: SourceRule | undefined;
  multiSelected: PickedSource[];
  sourcePerson: string | undefined;
}

export function prepareToolCheck(context: ToolCheckContext) {
  const { op, slug, details, values, multi, multiSelected } = context;
  const validated = collectParams(details.params, values);
  forceOffline(op, details.params, validated.params);
  if (context.requirePair) validated.params.require_pair = true;
  const problems = {
    ...validated.errors,
    ...nonLocalFields(details.params, validated.params),
    ...recipeErrors(op, slug, details.params, values),
    ...(context.regionChooser ? regionErrors(context.regionMode, values) : {}),
    ...(context.trioCount === 3 ? trioErrors(values) : {}),
  };
  if (context.modeValue && !values[context.modeValue]) problems[context.modeValue] = message("next.recipe.chooseScore");
  if (context.pairedMate && !values.r2) problems.r2 = message("next.recipe.chooseMate");
  if (
    values.pgs_ids &&
    !validPgsIds(
      String(values.pgs_ids)
        .split(/\r?\n/)
        .filter((line) => line.trim())
    )
  ) {
    problems.pgs_ids = message("next.recipe.invalidPgsIds");
  }
  if (
    (op === "vcf/bgzf" || op === "vcf/sort") &&
    context.repair &&
    values.new_copy !== true &&
    !validated.params.output
  ) {
    problems.output = formText.chooseANewOutputFileFor;
  }
  const jointVcf = context.requirePair && multiSelected.length === 1 && isVariantInput(multiSelected[0].path);
  if (multi && multiSelected.length < multi.minimum && !jointVcf) {
    if (multi.primary) delete problems[multi.primary];
    problems[multi.field] =
      op === "ancestry/relate"
        ? formText.selectAtLeastTwoSamplesOr
        : multi.minimum === 1
          ? formText.selectAtLeastOneFileOr
          : formText.selectAtLeastTwoFiles;
  }
  if (
    op === "analyze/comprehensive" &&
    multi &&
    context.sourcePerson &&
    multiSelected.some((entry) => entry.person && entry.person.id !== context.sourcePerson)
  ) {
    problems[multi.field] = formText.chooseVariantCallsFromTheSame;
  }
  return {
    params: validated.params,
    problems,
    entered: Object.values(values).some((value) => typeof value === "boolean" || Boolean(value.trim())),
  };
}
