import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import { hasOperationLabel, jobTitle, operationLabel } from "../src/jobs/details.ts";
import { opLabels } from "../src/jobs/op-labels.ts";
import { activeLocale, message, setLocale, type Locale } from "../src/locale.ts";
import { catalog, operationLabels } from "../src/tools/catalog.ts";
import { choiceLabel, choiceLabels, hasChoiceLabel } from "../src/tools/choice-labels.ts";
import { recipeCompatibility } from "../src/tools/compatibility.ts";
import { buildDestructivePlan } from "../src/tools/destructive-confirm.ts";
import { extraFieldLabels } from "../src/tools/field-labels.ts";
import { fieldLabel, hasFieldLabel } from "../src/tools/recipe-copy.ts";
import { offeredChoices, recipeFor, resolveRows, scoresOp } from "../src/tools/recipes.ts";
import { groupedFields, type FieldSchema, type InputSchema } from "../src/tools/schema.ts";

interface MockField {
  type: string;
  nullable?: boolean;
  enum?: string[];
  items?: string | { type?: string; enum?: string[] };
  path?: boolean;
}

interface MockSchema {
  ops: Record<string, { required?: string[]; fields: Record<string, MockField> }>;
}

const LOCALES: readonly Locale[] = ["en", "de", "fr", "pt-BR"];
const LOWERCASE_IDENTIFIER = /^[a-z][a-z0-9-]*$/;
// Proper noun whose established upstream spelling is lowercase.
const ALLOWED_LOWERCASE_LABELS = new Set(["vep-rs"]);
// Standard genetics base-pair notation and consumer chip version strings, not op paths.
const ALLOWED_SLASH_TOKENS = /\b(?:A\/T|C\/G|v1\/v2)\b/g;

// Retired HTTP op names from core/command_migration.py RENAMED_COMMANDS.
const RETIRED_OPS = new Set([
  "qc/ancestry",
  "qc/relate",
  "qc/roh",
  "lineage/y-haplogroup",
  "lineage/mt-haplogroup",
  "vcf/acmg",
  "vcf/pharmcat",
  "vcf/callability",
  "typing/cyp2d6",
  "typing/hla",
  "typing/smn",
  "typing/str",
  "typing/paraphase",
  "typing/target-cnv",
  "score/pgs",
  "panel/bed",
  "panel/check",
  "panel/audit",
  "align",
  "realign",
  "basecall",
  "bam/sort",
  "bam/unsort",
  "bam/index",
  "bam/unindex",
  "bam/merge",
  "fastq/split",
  "extract/bam-subset",
  "repair/ftdna-bam",
  "fastq/archive",
  "fastq/restore",
  "report",
  "report-delta",
  "lookup",
  "info/gene",
  "analyze/comprehensive",
  "analyze/batch-gen",
  "deps/list",
  "deps/check",
  "deps/ready",
  "deps/install",
  "deps/uninstall",
  "ref/needs",
  "ref/clair3-onnx",
  "qc/fake-data",
  "benchmark",
  "fastq/merge",
  "pet-align",
  "info/calculate-coverage",
  "info/coverage-sample",
  "vcf/gvcf-to-vcf",
  "bam/to-cram",
  "bam/to-bam",
  "bam/unalign",
  "bam/to-ubam",
  "qc/multiqc-metrics",
  "mygenomes/list",
  "mygenomes/show",
  "mygenomes/scan",
  "mygenomes/import",
  "mygenomes/add",
  "mygenomes/remove",
  "mygenomes/set",
  "mygenomes/migrate",
  "sample/show",
  "sample/set",
  "sample/unset",
  "sample/detect-sex",
  "example-genome/list",
  "example-genome/download",
  "ref/test-genome",
  "ref/dense-sa",
  "ref/verify",
  "ref/count-ns",
  "ref/download",
  "ref/library",
  "ref/library-list",
  "ref/library-delete",
  "info",
  "fastq/info",
  "vcf/info",
  "raw/info",
  "bam/identify",
  "microarray",
  "info/chip",
  "extract/region",
  "extract/hirisplex-s",
  "vcf/clair3-onnx",
  "raw/compare",
  "raw/phase",
  "ref/aadr",
  "ref/acmg-data",
  "ref/alphamissense",
  "ref/ancestry",
  "ref/bootstrap",
  "ref/cadd",
  "ref/clinvar",
  "ref/cytobands",
  "ref/dbsnp",
  "ref/gene-map",
  "ref/gerp",
  "ref/gnomad",
  "ref/gnomad-sv",
  "ref/gtex",
  "ref/haplogrep",
  "ref/imputation",
  "ref/microarray-targets",
  "ref/pharmgkb",
  "ref/phylop",
  "ref/recheck",
  "ref/regulatory",
  "ref/revel",
  "ref/somalier",
  "ref/spliceai",
  "ref/ybrowse",
  "ref/yleaf",
  "vep/download",
  "vep/verify",
  "vep/delete",
]);

function loadApiSpec(): MockSchema {
  const path = new URL("../dev-mock/shared/data/api-schema.js", import.meta.url);
  const context: { WGSMSchema?: MockSchema } = {};
  vm.runInNewContext(readFileSync(path, "utf8"), context);
  assert.ok(context.WGSMSchema?.ops, "api-schema.js must define WGSMSchema.ops");
  return context.WGSMSchema;
}

function toInputSchema(entry: MockSchema["ops"][string]): InputSchema {
  const properties: Record<string, FieldSchema> = {};
  for (const [name, field] of Object.entries(entry.fields)) {
    const itemEnum = typeof field.items === "object" ? field.items.enum : undefined;
    const itemType = typeof field.items === "string" ? field.items : (field.items?.type ?? "string");
    properties[name] = {
      type: field.nullable ? [field.type, "null"] : field.type,
      enum: field.enum,
      format: field.path ? "path" : undefined,
      items: field.type === "array" ? { type: itemType, enum: itemEnum } : undefined,
    };
  }
  return { properties, required: entry.required };
}

function assertHumanisedLabel(label: string, context: string, { allowSlashNotation = false } = {}) {
  assert.ok(label.trim().length > 0, `${context}: label must not be empty`);
  assert.ok(!label.startsWith("next."), `${context}: unresolved catalog key ${JSON.stringify(label)}`);
  assert.ok(!label.includes("_"), `${context}: label must not contain '_': ${JSON.stringify(label)}`);
  const slashChecked = allowSlashNotation ? label.replace(ALLOWED_SLASH_TOKENS, "") : label;
  assert.ok(!slashChecked.includes("/"), `${context}: label must not contain '/': ${JSON.stringify(label)}`);
  if (!ALLOWED_LOWERCASE_LABELS.has(label)) {
    assert.ok(
      !LOWERCASE_IDENTIFIER.test(label),
      `${context}: label must not be an all-lowercase identifier: ${JSON.stringify(label)}`
    );
  }
}

test("#2282: every API op, catalog op and opLabels entry has a humanised label in all locales and never uses retired names", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const spec = loadApiSpec();
  const allOps = new Set<string>([
    ...Object.keys(spec.ops),
    ...Object.keys(opLabels),
    ...Object.keys(operationLabels),
    ...catalog.flatMap(({ ops }) => ops),
  ]);

  for (const op of allOps) {
    assert.ok(!RETIRED_OPS.has(op), `Retired op name must not be reintroduced: ${op}`);
    assert.ok(hasOperationLabel(op), `Missing operation label for ${op}`);
  }

  for (const locale of LOCALES) {
    setLocale(locale);
    const unknown = message("next.jobs.task.unknown");
    assertHumanisedLabel(unknown, `unknown op fallback (${locale})`);
    for (const op of allOps) {
      const label = jobTitle({ op });
      assertHumanisedLabel(label, `jobTitle(${op}) [${locale}]`);
      assert.notEqual(label, op, `jobTitle(${op}) [${locale}] leaked raw op`);
      assert.notEqual(label, unknown, `jobTitle(${op}) [${locale}] fell back to generic label`);
    }
    for (const [op, label] of Object.entries(operationLabels)) {
      assertHumanisedLabel(label, `operationLabels[${op}] [${locale}]`);
    }
  }

  setLocale("en");
  assert.equal(jobTitle({ op: "call/small" }), "Variant calling");
  assert.equal(jobTitle({ op: "qc/coverage" }), "Detailed Coverage");
  assert.equal(jobTitle({ op: "qc/coverage", recipe_selector: "quick" }), "Quick coverage estimate");
});

test("#2282: every API schema field has a humanised label in all locales", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const spec = loadApiSpec();

  for (const locale of LOCALES) {
    setLocale(locale);
    const unknown = message("next.tools.unknownField");
    assertHumanisedLabel(unknown, `unknown field fallback (${locale})`);
    for (const [op, entry] of Object.entries(spec.ops)) {
      const schema = toInputSchema(entry);
      const fields = groupedFields(schema, op).flatMap(({ fields }) => fields);
      for (const field of fields) {
        assert.ok(hasFieldLabel(field.name, op), `Missing field label for ${op}.${field.name}`);
        assertHumanisedLabel(field.label, `field ${op}.${field.name} [${locale}]`, { allowSlashNotation: true });
        assert.notEqual(field.label, unknown, `field ${op}.${field.name} [${locale}] fell back to generic label`);
      }
    }
    for (const name of Object.keys(extraFieldLabels)) {
      const label = fieldLabel(name);
      assertHumanisedLabel(label, `extraFieldLabels.${name} [${locale}]`, { allowSlashNotation: true });
      assert.notEqual(label, unknown, `extraFieldLabels.${name} [${locale}] fell back to generic label`);
    }
  }
});

test("#2282: every API enum value, recipe choice and compatibility value has a humanised label in all locales", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const spec = loadApiSpec();

  for (const locale of LOCALES) {
    setLocale(locale);
    const unknown = message("next.tools.unknownOption");
    assertHumanisedLabel(unknown, `unknown option fallback (${locale})`);

    for (const [op, entry] of Object.entries(spec.ops)) {
      const schema = toInputSchema(entry);
      for (const [name, prop] of Object.entries(schema.properties)) {
        const values = [...(prop.enum ?? []), ...(prop.items?.enum ?? [])].filter(
          (value): value is string => typeof value === "string"
        );
        for (const value of values) {
          assert.ok(hasChoiceLabel(value, { op, field: name }), `Missing enum label for ${op}.${name}=${value}`);
          const label = choiceLabel(value, { op, field: name });
          assertHumanisedLabel(label, `enum ${op}.${name}=${value} [${locale}]`);
          assert.notEqual(label, unknown, `enum ${op}.${name}=${value} [${locale}] fell back to generic label`);
        }
      }
      const compat = recipeCompatibility(op, schema);
      if (compat) {
        for (const build of compat.builds) assertHumanisedLabel(build, `compat build ${op} [${locale}]`);
        for (const platform of compat.platforms) assertHumanisedLabel(platform, `compat platform ${op} [${locale}]`);
      }
    }

    for (const value of Object.keys(choiceLabels)) {
      const label = choiceLabel(value);
      assertHumanisedLabel(label, `choiceLabels[${value}] [${locale}]`);
      assert.notEqual(label, unknown, `choiceLabels[${value}] [${locale}] fell back to generic label`);
    }

    for (const { slug, ops } of catalog) {
      for (const op of slug === "scores" ? [scoresOp, ...ops] : ops) {
        const recipe = recipeFor(op, slug);
        if (!recipe) continue;
        for (const row of recipe.rows) {
          if (typeof row === "string") continue;
          if (row.label)
            assertHumanisedLabel(row.label, `recipe ${op}.${row.name} label [${locale}]`, { allowSlashNotation: true });
          for (const item of [...(row.choices ?? []), ...(row.finalExport ? [row.finalExport] : [])]) {
            assertHumanisedLabel(item.label, `recipe ${op}.${row.name} choice ${item.value} [${locale}]`, {
              allowSlashNotation: true,
            });
          }
        }
      }
    }
  }
});

test("#2282: compatibility strip uses established platform and build names without duplicates", () => {
  setLocale("en");
  const alignCompat = recipeCompatibility("reads/align", {
    properties: {
      r1: { type: "string", format: "path" },
      platform: {
        type: "string",
        enum: ["illumina", "dnbseq", "ultima", "pacbio", "hifi", "clr", "ont", "nanopore"],
      },
    },
  });
  assert.deepEqual(alignCompat?.platforms, [
    "Illumina",
    "DNBSEQ",
    "Ultima",
    "PacBio HiFi",
    "PacBio CLR",
    "Oxford Nanopore",
  ]);

  const buildCompat = recipeCompatibility("ancestry/admixture", {
    properties: {
      input: { type: "string", format: "path" },
      build: { type: "string", enum: ["hg19", "hg38", "t2t"] },
    },
  });
  assert.deepEqual(buildCompat?.builds, ["GRCh37", "GRCh38", "T2T-CHM13"]);
});

test("#2282: unknown ops, schema fields and enum values fail closed to generic labels instead of raw identifiers", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));

  for (const locale of LOCALES) {
    setLocale(locale);
    const unknownOp = message("next.jobs.task.unknown");
    const unknownField = message("next.tools.unknownField");
    const unknownOption = message("next.tools.unknownOption");

    for (const rawOp of ["future/op", "vcf/unknown_step", "custom_task", "rawop"]) {
      assert.equal(jobTitle({ op: rawOp }), unknownOp);
      assert.equal(operationLabel(rawOp), unknownOp);
    }

    const [section] = groupedFields({
      properties: {
        future_input: {
          type: "string",
          "x-ui-label": "Future input",
          "x-ui-help": "CLI --flag with ``future_input`` and None.",
          description: "Raw CLI docstring.",
        },
      },
    });
    assert.equal(section?.fields[0]?.label, unknownField);
    assert.equal(section?.fields[0]?.help, undefined);

    for (const rawEnum of ["denovo_new", "foo/bar", "rawvalue", "UNKNOWN_TOKEN"]) {
      assert.equal(choiceLabel(rawEnum), unknownOption);
    }

    const plan = buildDestructivePlan(
      {
        op: "future/delete",
        kind: "job",
        summary: "",
        destructive: true,
        params: { properties: { unknown_flag: { type: "boolean" } } },
      },
      { unknown_flag: true }
    );
    assert.deepEqual(plan.items, [unknownField]);
  }
});

test("#2632: bcftools uses a caller-neutral label for call/small and BCFtools Stats for qc/vcf engine", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const spec = loadApiSpec();
  const callSmall = spec.ops["call/small"];
  const qcVcf = spec.ops["qc/vcf"];
  assert.ok(callSmall, "api-schema.js must define call/small");
  assert.ok(qcVcf, "api-schema.js must define qc/vcf");

  for (const locale of LOCALES) {
    setLocale(locale);
    assert.equal(choiceLabel("bcftools"), "BCFtools");
    assert.equal(choiceLabel("bcftools", { op: "call/small", field: "caller" }), "BCFtools");
    assert.equal(choiceLabel("bcftools", { op: "qc/vcf", field: "engine" }), "BCFtools Stats");

    const callerField = resolveRows(
      toInputSchema(callSmall),
      recipeFor("call/small", "call-variants"),
      "call/small"
    ).find((field) => field.name === "caller");
    assert.ok(callerField, "call/small must expose caller field");
    const callerChoices = offeredChoices(callerField, callerField.presentation, "call/small");
    assert.equal(
      callerChoices.find((choice) => choice.value === "bcftools")?.label,
      "BCFtools",
      `call/small caller dropdown must label bcftools as BCFtools [${locale}]`
    );

    const engineField = resolveRows(toInputSchema(qcVcf), recipeFor("qc/vcf", "vcf-quality"), "qc/vcf").find(
      (field) => field.name === "engine"
    );
    assert.ok(engineField, "qc/vcf must expose engine field");
    const engineChoices = offeredChoices(engineField, engineField.presentation, "qc/vcf");
    assert.equal(
      engineChoices.find((choice) => choice.value === "bcftools")?.label,
      "BCFtools Stats",
      `qc/vcf engine selector must keep BCFtools Stats [${locale}]`
    );
  }
});

test("batch #48: new API operations and dataset and Y-STR choices have translated labels", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  for (const locale of LOCALES) {
    setLocale(locale);
    for (const op of ["microarray/to-vcf", "vcf/site-evidence"]) {
      assert.ok(hasOperationLabel(op), `${op} [${locale}]`);
      assertHumanisedLabel(operationLabel(op), `${op} [${locale}]`);
    }
    for (const op of ["data/get", "data/check", "data/remove"]) {
      const context = { op, field: "dataset" };
      assert.ok(hasChoiceLabel("mitoleaf", context), `${op} [${locale}]`);
      assert.match(choiceLabel("mitoleaf", context), /mitoLEAF/, `${op} [${locale}]`);
      assert.equal(operationLabel(op, "mitoleaf"), choiceLabel("mitoleaf", context), locale);
    }
    const context = { op: "lineage/y-str", field: "panel" };
    assert.ok(hasChoiceLabel("extended", context), locale);
    assertHumanisedLabel(choiceLabel("extended", context), `extended Y-STR [${locale}]`);
    if (locale === "en") {
      assert.equal(choiceLabel("mitoleaf"), "mitoLEAF published mitogenomes");
      assert.match(choiceLabel("extended", context), /uncalibrated/i);
    }
  }
});

test("#2165: lineage/y scoring choices keep the approved independent-method label in every locale", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const context = { op: "lineage/y", field: "engine" };
  for (const locale of LOCALES) {
    setLocale(locale);
    assert.ok(hasChoiceLabel("yleaf", context), locale);
    assert.match(choiceLabel("yleaf", context), /Yleaf/, locale);
    if (locale === "en")
      assert.equal(
        choiceLabel("yleaf", context),
        "Yleaf (default — fast targeted caller for modern 15x–30x WGS & BigY)"
      );
    assert.ok(hasChoiceLabel("callysnps", context), locale);
    assert.match(choiceLabel("callysnps", context), /callYsnps/, locale);
    if (locale === "en")
      assert.equal(
        choiceLabel("callysnps", context),
        "callYsnps (recommended for ancient DNA & low-pass <5x WGS; aDNA damage & TMRCA scoring)"
      );
    assert.ok(hasChoiceLabel("clade-finder", context), locale);
    assert.equal(
      choiceLabel("clade-finder", context),
      "Clade Finder-style scoring (independent implementation; formula documented here; not a parity claim with YSEQ's tool)",
      locale
    );
    assert.notEqual(choiceLabel("yleaf", context), choiceLabel("yleaf"), locale);
  }
});
