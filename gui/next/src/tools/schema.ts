import { activeLocale, message } from "../locale.ts";
import { fieldHelp, fieldLabel } from "./recipe-copy.ts";

export type Scalar = string | number | boolean;
export type Draft = string | boolean;
export type Params = Record<string, Scalar | Scalar[]>;

export interface FieldSchema {
  type: string | string[];
  description?: string;
  default?: unknown;
  enum?: unknown[];
  format?: string;
  minimum?: number;
  minItems?: number;
  maxItems?: number;
  items?: FieldSchema;
  "x-ui-group"?: string;
  "x-ui-advanced"?: boolean;
  "x-ui-order"?: number;
  "x-ui-help"?: string;
  "x-ui-label"?: string;
  "x-ui-label-key"?: string;
  "x-ui-help-key"?: string;
  "x-ui-path-kind"?: "file" | "directory" | "file_or_directory";
}

export interface InputSchema {
  properties: Record<string, FieldSchema>;
  required?: string[];
  "x-ui-groups"?: Array<{ id: string; label: string; "label-key"?: string }>;
  "x-ui-input-alternatives"?: string[][][];
  "x-certification"?: string;
  "x-certification-evidence"?: Record<string, unknown>;
}

export interface Field {
  name: string;
  label: string;
  help?: string;
  required: boolean;
  advanced: boolean;
  schema: FieldSchema;
}

export function fieldType(schema: FieldSchema): string {
  return typeof schema.type === "string" ? schema.type : (schema.type.find((type) => type !== "null") ?? "");
}

export function pathField(field: Field) {
  return field.schema.format === "path" || field.schema.items?.format === "path";
}

export function pathPicker(op: string, field: Field) {
  const declared = field.schema["x-ui-path-kind"] ?? field.schema.items?.["x-ui-path-kind"];
  const folder =
    declared === "directory" ||
    (!declared &&
      (/^(?:directory|outdir|workspace|results|.*_(?:dir|folder))$/.test(field.name) ||
        (op === "health/callability" && field.name === "ref")));
  const mode = folder
    ? "folder"
    : /^output(?:_file|_r2)?$/.test(field.name)
      ? "output"
      : declared === "file_or_directory"
        ? "file-or-folder"
        : "file";
  return { mode, reference: !folder && ["ref", "input_ref"].includes(field.name) } as const;
}

export function effectiveToolSchema(
  op: string,
  schema: InputSchema,
  drafts: Readonly<Record<string, Draft>>
): InputSchema {
  if (op !== "reads/convert" || drafts.to !== "ubam") return schema;
  const properties = { ...schema.properties };
  let changed = false;
  for (const name of ["r1", "r2"] as const) {
    const field = properties[name];
    if (field && field.format !== "path") {
      properties[name] = { ...field, format: "path", "x-ui-path-kind": "file" };
      changed = true;
    }
  }
  return changed ? { ...schema, properties } : schema;
}

export function groupedFields(schema: InputSchema, op?: string) {
  const declared = schema["x-ui-groups"] ?? [];
  /* eslint-disable wgse/no-hardcoded-copy -- Group labels only tell groups apart in code; no page shows them. */
  const groups = declared.some(({ id }) => id === "essentials")
    ? declared
    : [{ id: "essentials", label: "Essentials" }, ...declared];
  const sections = new Map(groups.map(({ id, label }) => [id, { label, fields: [] as Field[] }]));
  if (!sections.has("options")) sections.set("options", { label: "Options", fields: [] });
  /* eslint-enable wgse/no-hardcoded-copy */
  for (const [name, property] of Object.entries(schema.properties)) {
    const required = schema.required?.includes(name) ?? false;
    const group = sections.get(property["x-ui-group"] ?? "") ?? sections.get(required ? "essentials" : "options");
    group?.fields.push({
      name,
      required,
      schema: property,
      advanced: !required && property["x-ui-advanced"] === true,
      label: fieldLabel(name, op),
      help: fieldHelp(name, op),
    });
  }
  for (const { fields } of sections.values()) {
    fields.sort(
      (a, b) => Number(b.required) - Number(a.required) || (a.schema["x-ui-order"] ?? 0) - (b.schema["x-ui-order"] ?? 0)
    );
  }
  return [...sections.values()].filter(({ fields }) => fields.length);
}

export function incompatibleInputs(schema: InputSchema, name: string) {
  return (schema["x-ui-input-alternatives"] ?? []).flatMap((choices) => {
    const selected = choices.find(([input]) => input === name);
    return selected ? choices.filter((choice) => choice !== selected).flat() : [];
  });
}

function scalar(schema: FieldSchema, value: Draft): Scalar | undefined {
  const type = fieldType(schema);
  if (type === "boolean") return typeof value === "boolean" ? value : undefined;
  if (typeof value !== "string") return undefined;
  if (type === "string") return value;
  if (type === "integer" || type === "number") {
    const parsed = Number(value);
    if (
      !value.trim() ||
      !Number.isFinite(parsed) ||
      (type === "integer" && !Number.isSafeInteger(parsed)) ||
      (schema.minimum !== undefined && parsed < schema.minimum)
    )
      return undefined;
    return parsed;
  }
  return undefined;
}

// English labels are capitalised as titles; other languages keep their own case, such as German nouns.
const inSentence = (label: string) => (activeLocale() === "en" ? label.toLowerCase() : label);

export function collectParams(schema: InputSchema, drafts: Record<string, Draft>, op?: string) {
  const params: Params = Object.create(null) as Params;
  const errors: Record<string, string> = Object.create(null) as Record<string, string>;
  for (const { fields } of groupedFields(schema, op))
    for (const field of fields) {
      const { name, label, required, schema: property } = field;
      const value = Object.hasOwn(drafts, name) ? drafts[name] : undefined;
      if (value === undefined || value === "" || (required && typeof value === "string" && !value.trim())) {
        if (required) errors[name] = message("next.recipe.enterField", { field: inSentence(label) });
        continue;
      }
      const element = property.items;
      if (fieldType(property) === "array" && element && typeof value === "string") {
        const items = value.split(/\r?\n/).filter((line) => line.trim());
        const parsed = items.map((item) => scalar(element, item));
        if (
          parsed.length >= (property.minItems ?? 1) &&
          parsed.length <= (property.maxItems ?? Infinity) &&
          parsed.every((item): item is Scalar => item !== undefined && (!element.enum || element.enum.includes(item)))
        ) {
          params[name] = parsed;
          continue;
        }
      } else {
        const parsed = scalar(property, value);
        if (parsed !== undefined && (!property.enum || property.enum.includes(parsed))) {
          params[name] = parsed;
          continue;
        }
      }
      errors[name] = message("next.recipe.checkField", { field: inSentence(label) });
    }
  return { params, errors };
}
