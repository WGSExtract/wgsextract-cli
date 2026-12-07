import { formatList, message } from "../locale.ts";
import type { Description } from "./api.ts";
import { formText } from "./form-text.ts";
import { isVariantInput, type PickedSource, type SourceRule } from "./multi-sources.ts";
import { activeToolDrafts, forceOffline, nonLocalFields } from "./offline-preflight.ts";
import { validPgsIds } from "./ordered-values.ts";
import type { Recipe } from "./recipe-types.ts";
import { recipeErrors, regionErrors, trioErrors, type PresentedField, type RegionMode } from "./recipes.ts";
import { collectParams, incompatibleInputs, type Draft } from "./schema.ts";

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
  multiSelected: readonly PickedSource[];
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

export function prepareToolState(options: {
  details?: Description;
  drafts: Record<string, Draft>;
  inactive: readonly string[];
  op: string;
  slug: string;
  requirePair: boolean;
  regionChooser: boolean;
  regionGene: boolean;
  panelScopeName?: string;
  regionMode: RegionMode;
  regionValue?: Draft;
  trioCount: number;
  modeOptions?: readonly { value: string }[];
  modeValue?: string;
  hasMate: boolean;
  paired: boolean;
  repair: string | null;
  multi?: SourceRule;
  multiSelected: readonly PickedSource[];
  pedigreeRecords?: readonly string[];
  sourcePerson?: string;
}) {
  const values = activeToolDrafts(options);
  return {
    values,
    validation: options.details
      ? prepareToolCheck({
          ...options,
          details: options.details,
          values,
          modeValue: options.modeValue,
          pairedMate: options.hasMate && options.paired,
          multi: options.multi,
          sourcePerson: options.sourcePerson,
        })
      : undefined,
  };
}

export function applyDraftUpdate(options: {
  op: string;
  name: string;
  value: Draft;
  drafts: Record<string, Draft>;
  errors: Record<string, string>;
  recipe?: Recipe;
  operation?: Description;
  modeOptions?: readonly { value: string }[];
  rows: readonly PresentedField[];
}): string | undefined {
  const { op, name, value, drafts, errors, recipe, operation, modeOptions, rows } = options;
  let notice: string | undefined;
  if (recipe?.sourceRoles && Object.hasOwn(recipe.sourceRoles, name) && drafts[name] !== value) {
    const sampleField = `${name}_sample`;
    drafts[sampleField] = "";
    delete errors[sampleField];
  }
  if (
    op === "vcf/chain-annotate" &&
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
    operation &&
    !modeOptions?.some((option) => option.value === name) &&
    (value === true || (typeof value === "string" && value.trim()))
  ) {
    const incompatible = incompatibleInputs(operation.params, name);
    if (incompatible.length) {
      const cleared = incompatible.flatMap((fieldName) => {
        const field = rows.find((row) => row.name === fieldName);
        return field && drafts[fieldName] ? [field] : [];
      });
      for (const field of cleared) {
        drafts[field.name] = "";
        delete errors[field.name];
      }
      if (cleared.length) {
        const label = rows.find((field) => field.name === name)?.label ?? name;
        notice = message("next.tools.form.cleared", {
          fields: formatList(cleared.map((field) => field.label)),
          label,
        });
      }
    }
  }
  drafts[name] = value;
  delete errors[name];
  return notice;
}
