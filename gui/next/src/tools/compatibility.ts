import { primaryInputs, sourceFormats } from "./context.ts";
import { fieldType, type InputSchema } from "./schema.ts";

const mainRecipes = new Set([
  "align",
  "realign",
  "vcf/call",
  "vcf/deepvariant",
  "vcf/gatk",
  "vcf/clair3",
  "vep/run",
  "vcf/table",
  "report",
  "vcf/trio",
  "score/pgs",
  "microarray",
  "vcf/chain-annotate",
  "vcf/gnomad",
  "vcf/revel",
  "vcf/alphamissense",
  "vcf/cadd",
  "vcf/spliceai",
  "vcf/gerp",
  "vcf/phylop",
]);

function choices(schema: InputSchema, field: string) {
  const property = schema.properties[field];
  return property && fieldType(property) === "string"
    ? (property.enum ?? []).filter((value): value is string => typeof value === "string" && Boolean(value))
    : [];
}

export function recipeCompatibility(op: string, schema: InputSchema, roles: readonly string[] = []) {
  if (!mainRecipes.has(op)) return;
  const fields = [...primaryInputs(op, schema).map(({ name }) => name), ...roles];
  return {
    formats: [...new Set(fields.flatMap((name) => sourceFormats(op, name)))],
    builds: choices(schema, schema.properties.vep_assembly ? "vep_assembly" : "build"),
    platforms: choices(schema, "platform"),
  };
}
