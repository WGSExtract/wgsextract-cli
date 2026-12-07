import { primaryInputs, sourceFormats } from "./context.ts";
import { fieldType, type InputSchema } from "./schema.ts";
import { catalog } from "./catalog.ts";
import { sourceRule } from "./multi-sources.ts";

const mainRecipes = new Set([
  "reads/align",
  "reads/realign",
  "vcf/call",
  "vcf/deepvariant",
  "vcf/gatk",
  "vcf/clair3",
  "vep/run",
  "vcf/table",
  "report",
  "vcf/trio",
  "health/pgs",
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
    builds: choices(schema, schema.properties.vep_assembly ? "vep_assembly" : "build"),
    platforms: choices(schema, "platform"),
  };
}
