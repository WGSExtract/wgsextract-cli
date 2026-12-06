import { localPath } from "../guided/operations.ts";
import type { GenomeFile } from "../library.ts";
import { message } from "../locale.ts";
import { ApiError, type Description } from "./api.ts";
import { formText } from "./form-text.ts";
import { isVariantInput, type PickedSource, type SourceRule } from "./multi-sources.ts";
import { validPgsIds } from "./ordered-values.ts";
import { recipeErrors, regionErrors, trioErrors, type RegionMode } from "./recipes.ts";
import { collectParams, groupedFields, pathField, type Draft, type InputSchema, type Params } from "./schema.ts";

export function onlineOnlySelected(sources: readonly { file: GenomeFile }[], multi: readonly PickedSource[]) {
  const all = [...sources.map(({ file }) => file), ...multi.flatMap(({ file }) => (file ? [file] : []))];
  return all.filter(
    (item, index, list) => item.status === "online_only" && list.findIndex(({ id }) => id === item.id) === index
  );
}

export function activeToolDrafts(options: {
  drafts: Record<string, Draft>;
  inactive: readonly string[];
  hasMate: boolean;
  paired: boolean;
  modeOptions?: readonly { value: string }[];
  modeValue?: string;
  multi?: SourceRule;
  multiSelected: readonly PickedSource[];
  pedigreeRecords?: readonly string[];
  regionChooser: boolean;
  regionGene: boolean;
  panelScopeName?: string;
  regionMode: RegionMode;
  regionValue?: Draft;
}) {
  const { drafts, inactive, hasMate, paired, modeOptions, modeValue, multi, multiSelected, pedigreeRecords } = options;
  const values = Object.fromEntries(Object.entries(drafts).filter(([name]) => !inactive.includes(name)));
  if (hasMate && !paired) delete values.r2;
  for (const { value } of modeOptions ?? []) if (value !== modeValue) delete values[value];
  if (multi) {
    const paths = multiSelected.map(({ path }) => path);
    if (multi.primary) values[multi.primary] = paths.shift() ?? "";
    values[multi.field] = paths.join("\n");
  }
  if (pedigreeRecords) {
    delete values.ped;
    values.pedigree_records = pedigreeRecords.join("\n");
  }
  if (!options.regionChooser) return values;
  delete values.region;
  if (options.regionGene) delete values.gene;
  if (options.panelScopeName) delete values[options.panelScopeName];
  if (options.regionMode === "bed") values.bed = drafts.bed ?? "";
  else if (options.regionMode === "gene") values.gene = drafts.gene ?? "";
  else if (options.regionMode !== "whole") values.region = options.regionValue ?? "";
  return values;
}

export function forceOffline(op: string, schema: InputSchema, params: Params) {
  if (Object.hasOwn(schema.properties, "network")) params.network = "off";
  if (Object.hasOwn(schema.properties, "allow_large_download")) params.allow_large_download = false;
  if (Object.hasOwn(schema.properties, "download")) params.download = false;
  if (op === "vcf/acmg" && schema.properties.site_data?.enum?.includes("library") && params.site_data !== "auto")
    params.site_data = "library";
}

export function nonLocalFields(schema: InputSchema, params: Params) {
  return Object.fromEntries(
    groupedFields(schema)
      .flatMap(({ fields }) => fields)
      .filter(
        (field) =>
          pathField(field) && [params[field.name]].flat().some((path) => typeof path === "string" && !localPath(path))
      )
      .map(({ name }) => [name, message("next.recipe.localPathsOnly")])
  );
}

export function preflightFailure(error: unknown): { diagnostic?: ApiError; message: string } {
  if (!(error instanceof ApiError)) return { message: formText.couldNotCheckTheseSettingsTry };
  if (error.status === 404) return { message: formText.thisServerDoesNotOfferPreflight };
  return { diagnostic: error, message: "" };
}

export function prepareToolCheck(options: {
  details: Description;
  values: Record<string, Draft>;
  op: string;
  slug: string;
  requirePair: boolean;
  regionChooser: boolean;
  regionMode: RegionMode;
  trioCount: number;
  modeValue?: string;
  hasMate: boolean;
  paired: boolean;
  repair: string | null;
  multi?: SourceRule;
  multiSelected: readonly PickedSource[];
  sourcePerson?: string;
}) {
  const { details, values, op, slug, requirePair, regionChooser, regionMode, trioCount, modeValue } = options;
  const { hasMate, paired, repair, multi, multiSelected, sourcePerson } = options;
  const validated = collectParams(details.params, values);
  forceOffline(op, details.params, validated.params);
  if (requirePair) validated.params.require_pair = true;
  const problems = {
    ...validated.errors,
    ...nonLocalFields(details.params, validated.params),
    ...recipeErrors(op, slug, details.params, values),
    ...(regionChooser ? regionErrors(regionMode, values) : {}),
    ...(trioCount === 3 ? trioErrors(values) : {}),
  };
  if (modeValue && !values[modeValue]) problems[modeValue] = message("next.recipe.chooseScore");
  if (hasMate && paired && !values.r2) problems.r2 = message("next.recipe.chooseMate");
  if (
    values.pgs_ids &&
    !validPgsIds(
      String(values.pgs_ids)
        .split(/\r?\n/)
        .filter((line) => line.trim())
    )
  )
    problems.pgs_ids = message("next.recipe.invalidPgsIds");
  if ((op === "vcf/bgzf" || op === "vcf/sort") && repair && values.new_copy !== true && !validated.params.output) {
    problems.output = formText.chooseANewOutputFileFor;
  }
  const jointVcf = requirePair && multiSelected.length === 1 && isVariantInput(multiSelected[0].path);
  if (multi && multiSelected.length < multi.minimum && !jointVcf) {
    if (multi.primary) delete problems[multi.primary];
    problems[multi.field] =
      op === "qc/relate"
        ? formText.selectAtLeastTwoSamplesOr
        : multi.minimum === 1
          ? formText.selectAtLeastOneFileOr
          : formText.selectAtLeastTwoFiles;
  }
  if (
    op === "analyze/comprehensive" &&
    multi &&
    sourcePerson &&
    multiSelected.some((entry) => entry.person && entry.person.id !== sourcePerson)
  ) {
    problems[multi.field] = formText.chooseVariantCallsFromTheSame;
  }
  return {
    params: validated.params,
    problems,
    entered: Object.values(values).some((value) => typeof value === "boolean" || Boolean(value.trim())),
  };
}
