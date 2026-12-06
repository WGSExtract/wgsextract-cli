import { localPath } from "../guided/operations.ts";
import { message } from "../locale.ts";
import { ApiError } from "./api.ts";
import { formText } from "./form-text.ts";
import { isVariantInput, type PickedSource, type SourceRule } from "./multi-sources.ts";
import { validPgsIds } from "./ordered-values.ts";
import { groupedFields, pathField, type Draft, type InputSchema, type Params } from "./schema.ts";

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

export function extraToolProblems(
  op: string,
  values: Record<string, Draft>,
  params: Params,
  problems: Record<string, string>,
  context: {
    modeValue?: string;
    matePaired: boolean;
    repair: string | null;
    requirePair: boolean;
    multi?: SourceRule;
    multiSelected: PickedSource[];
    sourcePerson?: string;
  }
) {
  const { modeValue, matePaired, repair, requirePair, multi, multiSelected, sourcePerson } = context;
  if (modeValue && !values[modeValue]) problems[modeValue] = message("next.recipe.chooseScore");
  if (matePaired && !values.r2) problems.r2 = message("next.recipe.chooseMate");
  if (
    values.pgs_ids &&
    !validPgsIds(
      String(values.pgs_ids)
        .split(/\r?\n/)
        .filter((line) => line.trim())
    )
  )
    problems.pgs_ids = message("next.recipe.invalidPgsIds");
  if (op === "vcf/bgzf" && repair && values.new_copy !== true && !params.output) {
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
}

export function preflightFailure(error: unknown): { diagnostic?: ApiError; message: string } {
  if (!(error instanceof ApiError)) return { message: formText.couldNotCheckTheseSettingsTry };
  if (error.status === 404) return { message: formText.thisServerDoesNotOfferPreflight };
  return { diagnostic: error, message: "" };
}
