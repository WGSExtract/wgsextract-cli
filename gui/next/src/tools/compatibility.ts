import { primaryInputs, sourceFormats } from "./context.ts";
import { fieldType, type InputSchema } from "./schema.ts";
import { catalog } from "./catalog.ts";
import { sourceRule } from "./multi-sources.ts";
import { choiceLabel } from "./recipe-copy.ts";

const mainRecipes = new Set([
  "reads/align",
  "reads/realign",
  "call/all",
  "vcf/deepvariant",
  "vcf/gatk",
  "vcf/clair3",
  "annotate/vep",
  "vcf/export",
  "report",
  "vcf/trio",
  "health/pgs",
  "microarray",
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

function humanisedChoices(values: readonly string[]) {
  return [...new Set(values.map((value) => choiceLabel(value)))];
}

function platformChoices(schema: InputSchema) {
  const raw = rawChoices(schema, "platform");
  const hasPacbioVariant = raw.includes("hifi") || raw.includes("clr");
  return humanisedChoices(hasPacbioVariant ? raw.filter((value) => value.toLowerCase() !== "pacbio") : raw);
}

const compactGroups = new Set(["Quality", "Files", "Extract", "Lineage"]);
export const compactRecipes = new Set(
  catalog.filter(({ group }) => compactGroups.has(group)).flatMap(({ ops }) => [...ops])
);

export function recipeCompatibility(op: string, schema: InputSchema, roles: readonly string[] = []) {
  if (!mainRecipes.has(op) && !compactRecipes.has(op)) return;
  const fields = [
    ...primaryInputs(op, schema).map(({ name }) => name),
    ...roles.filter((name) => schema.properties[name]),
  ];
  const multi = sourceRule(op, schema);
  const formats = multi ? (multi.anyFile ? [] : multi.formats) : fields.flatMap((name) => sourceFormats(op, name));
  return {
    formats: [...new Set(formats)],
    builds: humanisedChoices(rawChoices(schema, schema.properties.vep_assembly ? "vep_assembly" : "build")),
    platforms: platformChoices(schema),
  };
}
