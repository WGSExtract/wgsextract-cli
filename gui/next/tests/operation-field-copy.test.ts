import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import { activeLocale, message, setLocale, type Locale } from "../src/locale.ts";
import { catalog } from "../src/tools/catalog.ts";
import { extraFieldLabels } from "../src/tools/field-labels.ts";
import { perOperationCopy } from "../src/tools/operation-field-copy.ts";
import { fieldHelp, fieldLabel, hasFieldLabel } from "../src/tools/recipe-copy.ts";
import { recipeFor, resolveRows } from "../src/tools/recipes.ts";
import type { InputSchema } from "../src/tools/schema.ts";
import { sharedFieldMeanings } from "./field-audit.ts";

const LOCALES: readonly Locale[] = ["en", "de", "fr", "pt-BR"];

function mockFieldUsers(): Map<string, string[]> {
  const context: { WGSMSchema?: { ops: Record<string, { fields: Record<string, unknown> }> } } = {};
  vm.runInNewContext(readFileSync(new URL("../dev-mock/shared/data/api-schema.js", import.meta.url), "utf8"), context);
  assert.ok(context.WGSMSchema?.ops, "api-schema.js must define WGSMSchema.ops");
  const users = new Map<string, string[]>();
  for (const [op, { fields }] of Object.entries(context.WGSMSchema.ops))
    for (const name of Object.keys(fields)) users.set(name, [...(users.get(name) ?? []), op]);
  return users;
}

function withLocales(t: test.TestContext, check: (locale: Locale) => void) {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  for (const locale of LOCALES) {
    setLocale(locale);
    check(locale);
  }
}

test("#2282: every reused API field name is audited and per-operation names have copy for each operation", (t) => {
  for (const name of Object.keys(perOperationCopy)) {
    assert.ok(!Object.hasOwn(sharedFieldMeanings, name), `${name} cannot be both shared and per-operation`);
    assert.ok(!Object.hasOwn(extraFieldLabels, name), `${name} is per-operation and must not have a field-only label`);
    assert.equal(hasFieldLabel(name), false, `${name} is per-operation and must not have field-only copy`);
  }
  for (const [name, ops] of mockFieldUsers()) {
    if (ops.length < 2) continue;
    assert.ok(
      Object.hasOwn(sharedFieldMeanings, name) || Object.hasOwn(perOperationCopy, name),
      `${name} is used by ${ops.join(", ")}: audit whether it means the same in each operation`
    );
    if (!Object.hasOwn(perOperationCopy, name)) continue;
    for (const op of ops) assert.ok(hasFieldLabel(name, op), `${op}.${name} needs operation-specific copy`);
  }
  withLocales(t, (locale) => {
    const unknown = message("next.tools.unknownField");
    for (const [name, ops] of Object.entries(perOperationCopy)) {
      for (const op of Object.keys(ops)) {
        const label = fieldLabel(name, op);
        assert.notEqual(label, unknown, `${op}.${name} [${locale}]`);
        assert.ok(!label.startsWith("next."), `${op}.${name} [${locale}] has an unresolved label`);
        assert.ok(!fieldHelp(name, op)?.startsWith("next."), `${op}.${name} [${locale}] has unresolved help`);
      }
      assert.equal(fieldLabel(name, "future/op"), unknown, `${name} must not fall back for an unaudited operation`);
    }
  });
});

test("#2282: lineage force names the female-sample safeguard instead of the MultiQC report", (t) => {
  setLocale("en");
  t.after(() => setLocale("en"));
  for (const op of ["lineage/y", "lineage/y-private", "lineage/y-str"]) {
    assert.match(fieldLabel("force", op), /female-sample safeguard/i);
    assert.match(fieldHelp("force", op) ?? "", /declared or detected female/i);
  }
  assert.match(fieldLabel("force", "qc/multiqc"), /replace an existing report/i);
  assert.match(fieldLabel("force", "library/examples/get"), /download again/i);
  withLocales(t, (locale) => {
    assert.notEqual(fieldLabel("force", "lineage/y"), fieldLabel("force", "qc/multiqc"), locale);
  });
});

test("#2282: lineage/y min_score describes haplogroup prediction quality", () => {
  setLocale("en");
  assert.match(fieldLabel("min_score", "lineage/y"), /haplogroup prediction/i);
  assert.match(fieldHelp("min_score", "lineage/y") ?? "", /quality-control score/i);
  assert.doesNotMatch(fieldHelp("min_score", "lineage/y") ?? "", /separate file/i);
  assert.match(fieldLabel("min_score", "annotate/cadd"), /extra variant file/i);
});

test("#2282: mimalloc labels name the platform and tool each operation tunes", () => {
  setLocale("en");
  for (const op of ["call/small"]) {
    assert.match(fieldLabel("mimalloc", op), /Apple Silicon bcftools/);
    assert.doesNotMatch(`${fieldLabel("mimalloc", op)} ${fieldHelp("mimalloc", op)}`, /Windows|CRAM/);
  }
  assert.match(fieldLabel("mimalloc", "reads/convert"), /Windows CRAM/);
  assert.match(fieldHelp("mimalloc", "reads/convert") ?? "", /CRAM 3\.1/);
});

test("#2282: lineage/y assume_reference keeps its bias warning in the Tools form", (t) => {
  const schema: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      assume_reference: { type: "boolean", default: false, "x-ui-advanced": true },
    },
    required: ["input"],
  };
  const slug = catalog.find(({ ops }) => ops.includes("lineage/y"))?.slug;
  assert.ok(slug);
  withLocales(t, (locale) => {
    const field = resolveRows(schema, recipeFor("lineage/y", slug), "lineage/y").find(
      ({ name }) => name === "assume_reference"
    );
    const help = field?.presentation?.help ?? field?.help;
    assert.ok(help?.trim(), `assume_reference [${locale}] must show its warning`);
    if (locale === "en") {
      assert.match(help ?? "", /unsafe for variant-only or low-coverage VCFs/i);
      assert.match(help ?? "", /bias the haplogroup/i);
    }
  });
});

test("#2282: health/pgx absent_to_ref keeps its whole-genome restriction and alignment incompatibility", (t) => {
  withLocales(t, (locale) => {
    const help = fieldHelp("absent_to_ref", "health/pgx");
    assert.ok(help?.trim() && !help.startsWith("next."), `absent_to_ref [${locale}] must show its restriction`);
    if (locale === "en") {
      assert.match(help ?? "", /only for a whole-genome VCF that lists variants only/i);
      assert.match(help ?? "", /not compatible with a matching alignment/i);
      assert.match(help ?? "", /exome or targeted VCF.*PharmCAT diplotypes/i);
    }
  });
});

test("#2282: call/sv caller override keeps pbsv PacBio-only limit without changing health/repeats", (t) => {
  withLocales(t, (locale) => {
    const svHelp = fieldHelp("caller", "call/sv");
    const repeatHelp = fieldHelp("caller", "health/repeats");
    assert.ok(svHelp?.trim() && !svHelp.startsWith("next."), `call/sv.caller [${locale}]`);
    assert.ok(repeatHelp?.trim() && !repeatHelp.startsWith("next."), `health/repeats.caller [${locale}]`);
    assert.notEqual(svHelp, repeatHelp, locale);
    if (locale === "en") {
      // Blank picks pbsv for PacBio (Sniffles only without pbsv), Sniffles for
      // Nanopore and Delly for short reads (commands/vcf/structural.py).
      assert.match(svHelp ?? "", /pbsv for PacBio reads \(Sniffles if pbsv isn’t installed\)/);
      assert.match(svHelp ?? "", /Sniffles for Nanopore reads, Delly for short reads/);
      assert.match(svHelp ?? "", /pbsv works with PacBio reads only/);
      assert.match(repeatHelp ?? "", /locus catalog/i);
    }
  });
});

test("#1889: site-evidence copy describes point evidence instead of a marker panel or genotype call", (t) => {
  withLocales(t, (locale) => {
    const sites = fieldHelp("sites", "vcf/site-evidence");
    assert.ok(sites, locale);
    assert.ok(sites.trim() && !sites.startsWith("next."), locale);
    assert.notEqual(sites, fieldHelp("sites", "ancestry/relate"), locale);
    assert.notEqual(sites, fieldHelp("sites", "qc/contamination"), locale);
    const reference = fieldHelp("alignment_reference", "vcf/site-evidence");
    assert.ok(reference, locale);
    assert.ok(reference.trim() && !reference.startsWith("next."), locale);
    assert.equal(reference, fieldHelp("alignment_reference", "health/panel/audit"), locale);
    assert.doesNotMatch(reference, /GRCh38/, locale);
    assert.match(fieldHelp("alignment_reference", "health/pgx") ?? "", /GRCh38/, locale);
    if (locale === "en") {
      assert.match(fieldLabel("sites", "vcf/site-evidence"), /sites to inspect/i);
      assert.match(sites, /single-base BED.*TSV with 1-based positions.*VCF/);
      assert.match(fieldHelp("alignment", "vcf/site-evidence") ?? "", /no genotype is called/i);
      assert.match(fieldHelp("sample", "vcf/site-evidence") ?? "", /gVCF.*alignment.*SM tag must match/);
      assert.match(reference, /exact indexed FASTA.*matching reference from the local library/);
    }
  });
});

test("#1892: microarray to-vcf target copy keeps the source build unless a local liftOver is selected", (t) => {
  withLocales(t, (locale) => {
    assert.equal(fieldLabel("target", "microarray/to-vcf"), fieldLabel("target", "microarray/liftover"), locale);
    const help = fieldHelp("target", "microarray/to-vcf");
    assert.ok(help, locale);
    assert.ok(help.trim() && !help.startsWith("next."), locale);
    assert.notEqual(help, fieldHelp("target", "microarray/liftover"), locale);
    if (locale === "en") {
      assert.match(help, /leave blank to keep the source build/i);
      assert.match(help, /installed local liftOver chain/);
    }
  });
});

test("#2165: lineage/y engine help describes scoring, not a VEP cache", (t) => {
  withLocales(t, (locale) => {
    assert.ok(hasFieldLabel("engine", "lineage/y"), locale);
    assert.doesNotMatch(fieldHelp("engine", "lineage/y") ?? "", /VEP|cache/i, locale);
    assert.ok(hasFieldLabel("cross_check", "lineage/y"), locale);
    assert.match(fieldHelp("cross_check", "lineage/y") ?? "", /Yleaf/, locale);
  });
  setLocale("en");
  assert.match(fieldLabel("engine", "lineage/y"), /Y-DNA scoring engine/);
  assert.match(fieldHelp("engine", "lineage/y") ?? "", /not a parity claim with YSEQ's tool/);
  assert.match(fieldHelp("engine", "lineage/y") ?? "", /missing calls count as zero/);
  assert.match(fieldHelp("engine", "annotate/vep") ?? "", /cache/i);
});

test("#2161: segment comparison labels its second input as a VCF or microarray file in every locale", (t) => {
  const expected = {
    en: "Second VCF or microarray file",
    de: "Zweite VCF- oder Microarray-Datei",
    fr: "Second fichier VCF ou microarray",
    "pt-BR": "Segundo arquivo VCF ou de microarray",
  };
  withLocales(t, (locale) => {
    assert.equal(fieldLabel("input2", "qc/segments"), expected[locale]);
    assert.notEqual(fieldLabel("input2", "qc/segments"), fieldLabel("input2", "microarray/compare"));
    // The shared help describes cFASTA comparison.
    assert.ok(hasFieldLabel("min_cm", "qc/segments"), locale);
    assert.doesNotMatch(fieldHelp("min_cm", "qc/segments") ?? "", /cFASTA/, locale);
  });
});
