import { primaryInputs, sourceFormats } from "./context.ts";
import { fieldType, type InputSchema } from "./schema.ts";
import { catalog } from "./catalog.ts";
import { sourceRule } from "./multi-sources.ts";
import { choiceLabel } from "./recipe-copy.ts";

const mainRecipes = new Set([
  "reads/align",
  "reads/realign",
  "call/all",
  "call/small",
  "annotate/vep",
  "vcf/export",
  "report/make",
  "vcf/trio",
  "health/pgs",
  "microarray/make",
  "annotate/chain",
  "annotate/gnomad",
  "annotate/revel",
  "annotate/alphamissense",
  "annotate/cadd",
  "annotate/spliceai",
  "annotate/gerp",
  "annotate/phylop",
]);

function rawChoices(schema: InputSchema, field: string) {
  const property = schema.properties[field];
  return property && fieldType(property) === "string"
    ? (property.enum ?? []).filter((value): value is string => typeof value === "string" && Boolean(value))
    : [];
}

function humanisedChoices(values: readonly string[], field?: string, op?: string) {
  return [...new Set(values.map((value) => choiceLabel(value, { op, field })))];
}

function platformChoices(schema: InputSchema, op: string) {
  const raw = rawChoices(schema, "platform");
  const hasPacbioVariant = raw.includes("hifi") || raw.includes("clr");
  return humanisedChoices(
    hasPacbioVariant ? raw.filter((value) => value.toLowerCase() !== "pacbio") : raw,
    "platform",
    op
  );
}

const compactSlugs = new Set([
  "ancestry-proportions",
  "callability",
  "chip-info",
  "chromosome-set",
  "compare-raw",
  "consensus",
  "contamination",
  "convert-format",
  "coverage",
  "coverage-sample",
  "dfasta-compare",
  "dfasta-phase",
  "diploid-consensus",
  "file-info",
  "gene",
  "gvcf-to-vcf",
  "liftover-raw",
  "merge-fastq",
  "merge-raw",
  "merge-reads",
  "merge-vcf",
  "microarray",
  "mt-haplogroup",
  "mtdna",
  "multiqc",
  "read-quality",
  "read-subset",
  "reference-n-counts",
  "region",
  "relatedness",
  "repair-ftdna",
  "sample-facts",
  "sign-verify",
  "sort-index",
  "split-fastq",
  "unindex-vcf",
  "unmapped",
  "vcf-quality",
  "y-chromosome",
  "y-haplogroup",
  "y-str",
  "yfull",
]);
export const compactRecipes = new Set(
  catalog.filter(({ slug }) => compactSlugs.has(slug)).flatMap(({ ops }) => [...ops])
);

export function recipeCompatibility(op: string, schema: InputSchema, roles: readonly string[] = [], slug?: string) {
  if (!mainRecipes.has(op) && !compactRecipes.has(op)) return;
  const fields = [
    ...primaryInputs(op, schema, slug).map(({ name }) => name),
    ...roles.filter((name) => schema.properties[name]),
  ];
  const multi = op === "reads/merge" && slug === "merge-fastq" ? undefined : sourceRule(op, schema);
  const formats = multi
    ? multi.anyFile
      ? []
      : multi.formats
    : fields.flatMap((name) => sourceFormats(op, name, slug));
  const buildField = schema.properties.vep_assembly ? "vep_assembly" : "build";
  return {
    formats: [...new Set(formats)],
    builds: humanisedChoices(rawChoices(schema, buildField), buildField, op),
    platforms: slug === "pet-align" ? [] : platformChoices(schema, op),
  };
}
