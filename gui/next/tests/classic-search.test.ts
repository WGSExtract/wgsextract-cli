import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { parse } from "smol-toml";
import type { GenomeFile } from "../src/library.ts";
import { canMakeDfasta, canMakeYfull } from "../src/routes/library/model.ts";
import { searchEntries } from "../src/search.ts";
import { inactiveFields, readinessConfig, recipeDefaults } from "../src/tools/recipe-modes.ts";
import { recipeFor } from "../src/tools/recipes.ts";
import { YFULL_UPLOAD_URL } from "../src/tools/yfull-recipe.ts";

const classicStringsPath = fileURLToPath(new URL("../../examples/WGSExtract/strings/strings.en.toml", import.meta.url));

function makeFile(overrides: Partial<GenomeFile> & Pick<GenomeFile, "name" | "tag">): GenomeFile {
  return {
    id: overrides.name,
    location: `/fixture/${overrides.name}`,
    size_gb: 1,
    status: "ready",
    ...overrides,
  };
}

test("#2188: every Classic page title resolves to a New UI search destination", () => {
  const classic = parse(readFileSync(classicStringsPath, "utf8")) as Record<string, string>;
  const pageTitles = Object.entries(classic)
    .filter(([key]) => /^pages\.[^.]+\.title$/.test(key))
    .map(([key, title]) => [key, title] as const);
  assert.ok(pageTitles.length >= 15, `expected Classic page titles, found ${pageTitles.length}`);

  for (const [key, title] of pageTitles) {
    const matches = searchEntries(title, [], [], true);
    assert.ok(matches.length > 0, `Classic page ${key} (${title}) has no New UI search destination`);
  }

  const expectedHrefs: ReadonlyArray<readonly [query: string, href: string]> = [
    ["Generate dFASTA", "#tools/diploid-consensus"],
    ["yFull", "#tools/yfull"],
    ["Generate Microarray files", "#tools/microarray"],
    ["Pet FastQ", "#tools/pet-align"],
    ["Ancestral Roots", "#tools/ancestry-proportions"],
    ["My Genomes", "#library"],
    ["Reference Genomes", "#references/genomes"],
    ["Reference Data", "#references/data"],
    ["Tools", "#tools/programs"],
    ["Tools", "#tools"],
    ["Workflows", "#tools/comprehensive"],
    ["Workflow", "#tools/comprehensive"],
    ["Analyze & Report", "#tools/file-info"],
    ["Extract & Transform", "#tools/chromosome-set"],
    ["Settings", "#settings"],
  ];
  for (const [query, href] of expectedHrefs) {
    const matches = searchEntries(query, [], [], true);
    assert.ok(
      matches.some((entry) => entry.href === href),
      `Search for "${query}" should include ${href}; got ${matches.map((entry) => entry.href).join(", ")}`
    );
  }
});

test("#2188: person-page eligibility matches raw/to-fasta and extract/y-mt-extract inputs", () => {
  const bam = makeFile({ name: "sample.bam", tag: "BAM" });
  const cram = makeFile({ name: "sample.cram", tag: "CRAM" });
  const gvcf = makeFile({ name: "sample.g.vcf.gz", tag: "gVCF" });
  const vcf = makeFile({ name: "sample.vcf.gz", tag: "VCF" });
  const bcf = makeFile({ name: "sample.bcf", tag: "BCF" });
  const raw = makeFile({ name: "kit.txt", tag: "RAW" });
  const fastq = makeFile({ name: "reads_R1.fastq.gz", tag: "FASTQ" });
  const unindexed = makeFile({ name: "broken.bam", tag: "BAM", readiness: { index: "missing" } });
  const compressed = makeFile({ name: "orig.vcf", tag: "VCF", compressed_copy_id: "copy-id" });
  const bamMissingRef = makeFile({
    name: "grch38_no_ref.bam",
    tag: "BAM",
    readiness: { index: "present", catalog_reference: "missing" },
  });
  const bamUnindexedRef = makeFile({
    name: "grch38_unindexed_ref.bam",
    tag: "BAM",
    readiness: { index: "present", catalog_reference: "unindexed" },
  });
  const bamUnindexedNoRef = makeFile({
    name: "unindexed_no_ref.bam",
    tag: "BAM",
    readiness: { index: "missing", catalog_reference: "missing" },
  });
  const bamUnsortedNoRef = makeFile({
    name: "unsorted_no_ref.bam",
    tag: "BAM",
    readiness: { index: "present", coordinate_sorted: false, catalog_reference: "missing" },
  });
  const cramMissingRef = makeFile({
    name: "grch38_no_ref.cram",
    tag: "CRAM",
    readiness: { index: "present", catalog_reference: "missing" },
  });
  const cramUnindexedRef = makeFile({
    name: "grch38_unindexed_ref.cram",
    tag: "CRAM",
    readiness: { index: "present", catalog_reference: "unindexed" },
  });

  for (const ok of [bam, cram, gvcf, vcf, bcf]) assert.equal(canMakeDfasta(ok), true, ok.name);
  for (const bad of [raw, fastq, unindexed, compressed, bamMissingRef, bamUnindexedRef, cramMissingRef]) {
    assert.equal(canMakeDfasta(bad), false, bad.name);
  }

  for (const ok of [bam, cram, bamMissingRef, bamUnindexedRef]) assert.equal(canMakeYfull(ok), true, ok.name);
  for (const bad of [
    gvcf,
    vcf,
    bcf,
    raw,
    fastq,
    unindexed,
    bamUnindexedNoRef,
    bamUnsortedNoRef,
    cramMissingRef,
    cramUnindexedRef,
  ]) {
    assert.equal(canMakeYfull(bad), false, bad.name);
  }
});

test("#2188: YFull preset defaults to T2T, hides y_scope, requires T2Tv20 readiness and links upload docs", () => {
  const schema = {
    required: ["input"],
    properties: {
      input: { type: "string", format: "path" },
      t2t: { type: "boolean", default: false },
      y_scope: { type: "string", enum: ["primary", "associated"], default: "primary" },
    },
  };
  assert.deepEqual(recipeDefaults("extract/y-mt-extract", schema), { t2t: true });
  assert.deepEqual(inactiveFields("extract/y-mt-extract", { t2t: true }), ["y_scope"]);
  assert.deepEqual(inactiveFields("extract/y-mt-extract", { t2t: false }), []);
  assert.deepEqual(readinessConfig("extract/y-mt-extract", "yfull", "GRCh38", { t2t: true }), {
    genome: "T2Tv20",
    sourceBuild: "GRCh38",
  });
  assert.equal(readinessConfig("extract/y-mt-extract", "yfull", "GRCh38", { t2t: false }), undefined);
  const recipe = recipeFor("extract/y-mt-extract", "yfull");
  assert.equal(recipe?.externalLink?.href, YFULL_UPLOAD_URL);
  assert.match(recipe?.output ?? "", /_Y_MT_T2T\.bam/);
});
