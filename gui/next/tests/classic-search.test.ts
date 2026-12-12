import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { parse } from "smol-toml";
import type { GenomeFile } from "../src/library.ts";
import { canMakeDfasta, canMakeYfull } from "../src/routes/library/model.ts";
import { searchEntries } from "../src/search.ts";
import { activeLocale, message, setLocale } from "../src/locale.ts";
import { inactiveFields, readinessConfig, recipeDefaults } from "../src/tools/recipe-modes.ts";
import { recipeFor } from "../src/tools/recipes.ts";
import {
  YFULL_UPLOAD_URL,
  yfullInputStem,
  yfullOutputFilename,
  yfullOutputPreview,
  yfullOutputSuffix,
  yfullSummary,
  yfullT2tHelp,
} from "../src/tools/yfull-recipe.ts";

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
    ["Generate dFASTA", "/next/task/dfasta"],
    ["yFull", "/next/task/yfull"],
    ["Generate Microarray files", "/next/task/microarray"],
    ["Pet FastQ", "/next/task/pet"],
    ["Ancestral Roots", "/next/task/haplogroups"],
    ["My Genomes", "/next/"],
    ["Reference Genomes", "/next/references/genomes"],
    ["Reference Data", "/next/references/data"],
    ["Tools", "/next/programs"],
    ["Tools", "/next/tasks"],
    ["Installed programs", "/next/programs"],
    ["Tasks", "/next/tasks"],
    ["Workflows", "/next/task/several-people"],
    ["Workflow", "/next/task/several-people"],
    ["Analyze & Report", "/next/task/check"],
    ["Extract & Transform", "/next/task/extract"],
    ["Settings", "/next/settings"],
  ];
  for (const [query, href] of expectedHrefs) {
    const matches = searchEntries(query, [], [], true);
    assert.ok(
      matches.some((entry) => entry.href === href),
      `Search for "${query}" should include ${href}; got ${matches.map((entry) => entry.href).join(", ")}`
    );
  }
});

test("#2188: person-page eligibility matches consensus/dfasta and reads/extract inputs", () => {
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
  assert.deepEqual(recipeDefaults("reads/extract", schema, "yfull"), { t2t: true });
  assert.deepEqual(inactiveFields("reads/extract", { region: "ymt", t2t: true }), ["fastq", "poz", "y_scope"]);
  assert.deepEqual(inactiveFields("reads/extract", { region: "ymt", t2t: false }), ["fastq", "poz"]);
  assert.deepEqual(readinessConfig("reads/extract", "yfull", "GRCh38", { t2t: true }), {
    genome: "T2Tv20",
    sourceBuild: "GRCh38",
  });
  assert.equal(readinessConfig("reads/extract", "yfull", "GRCh38", { t2t: false }), undefined);
  const recipe = recipeFor("reads/extract", "yfull");
  assert.equal(recipe?.externalLink?.href, YFULL_UPLOAD_URL);
  assert.match(recipe?.output ?? "", /_Y_MT_T2T\.bam/);
});

test("#2188: YFull output preview follows CLI t2t and y_scope suffix rules", (t) => {
  assert.equal(yfullOutputSuffix({}), "_Y_MT_T2T.bam");
  assert.equal(yfullOutputSuffix({ t2t: true }), "_Y_MT_T2T.bam");
  assert.equal(yfullOutputSuffix({ t2t: true, y_scope: "associated" }), "_Y_MT_T2T.bam");
  assert.equal(yfullOutputSuffix({ t2t: false }), "_Y_MT.bam");
  assert.equal(yfullOutputSuffix({ t2t: false, y_scope: "primary" }), "_Y_MT.bam");
  assert.equal(yfullOutputSuffix({ t2t: false, y_scope: "associated" }), "_Y_MT_associated.bam");

  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");
  assert.equal(yfullOutputPreview({ t2t: true }), "YFull upload BAM (<name>_Y_MT_T2T.bam)");
  assert.equal(yfullOutputPreview({ t2t: true, y_scope: "associated" }), "YFull upload BAM (<name>_Y_MT_T2T.bam)");
  assert.equal(yfullOutputPreview({ t2t: false }), "Y and mtDNA BAM (<name>_Y_MT.bam)");
  assert.equal(yfullOutputPreview({ t2t: false, y_scope: "primary" }), "Y and mtDNA BAM (<name>_Y_MT.bam)");
  assert.equal(
    yfullOutputPreview({ t2t: false, y_scope: "associated" }),
    "Y and mtDNA BAM (<name>_Y_MT_associated.bam)"
  );

  setLocale("de");
  assert.equal(
    yfullOutputPreview({ t2t: false, y_scope: "associated" }),
    "Y- und mtDNA-BAM (<Name>_Y_MT_associated.bam)"
  );
});

test("#2301: YFull resolves <name> placeholder to the chosen source stem across preview, summary and T2T help", (t) => {
  assert.equal(yfullInputStem("/fixture/gordon_hg38.cram"), "gordon_hg38");
  assert.equal(yfullInputStem("C:\\genomes\\sample.hg38.final.bam"), "sample.hg38.final");
  assert.equal(yfullInputStem("\\\\server\\share\\sample.bam"), "sample");
  assert.equal(yfullInputStem("/allowed/run\\sample.bam"), "run\\sample");
  assert.equal(yfullInputStem("/allowed/.bam"), "");
  assert.equal(yfullInputStem(".bam"), "");
  assert.equal(yfullInputStem("/allowed/sample.fa.gz"), "sample");
  assert.equal(yfullInputStem(""), undefined);
  assert.equal(yfullInputStem("   "), undefined);
  assert.equal(yfullInputStem("/fixture/"), undefined);
  assert.equal(yfullInputStem("C:\\genomes\\"), undefined);
  assert.equal(yfullInputStem("C:"), undefined);

  assert.equal(yfullOutputFilename({ t2t: true }, "/fixture/gordon_hg38.cram"), "gordon_hg38_Y_MT_T2T.bam");
  assert.equal(yfullOutputFilename({ t2t: false }, "/fixture/gordon_hg38.cram"), "gordon_hg38_Y_MT.bam");
  assert.equal(
    yfullOutputFilename({ t2t: false, y_scope: "associated" }, "/fixture/gordon_hg38.cram"),
    "gordon_hg38_Y_MT_associated.bam"
  );
  assert.equal(yfullOutputFilename({ t2t: true }, "/allowed/.bam"), "_Y_MT_T2T.bam");
  assert.equal(yfullOutputFilename({ t2t: false }, "/allowed/.bam"), "_Y_MT.bam");
  assert.equal(yfullOutputFilename({ t2t: true }, "/allowed/run\\sample.bam"), "run\\sample_Y_MT_T2T.bam");
  assert.equal(yfullOutputFilename({ t2t: true, input: "/fixture/ada.bam" }), "ada_Y_MT_T2T.bam");
  assert.equal(yfullOutputFilename({ t2t: true }), undefined);

  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");
  assert.equal(
    yfullOutputPreview({ t2t: true }, "/fixture/gordon_hg38.cram"),
    "YFull upload BAM (gordon_hg38_Y_MT_T2T.bam)"
  );
  assert.equal(yfullOutputPreview({ t2t: true }, "/allowed/.bam"), "YFull upload BAM (_Y_MT_T2T.bam)");
  assert.equal(
    yfullOutputPreview({ t2t: false }, "/fixture/gordon_hg38.cram"),
    "Y and mtDNA BAM (gordon_hg38_Y_MT.bam)"
  );
  assert.equal(
    yfullOutputPreview({ t2t: false, y_scope: "associated" }, "/fixture/gordon_hg38.cram"),
    "Y and mtDNA BAM (gordon_hg38_Y_MT_associated.bam)"
  );
  assert.match(yfullSummary({ t2t: true }, ""), /<name>_Y_MT_T2T\.bam/);
  assert.match(yfullSummary({ t2t: true }, "/fixture/gordon_hg38.cram"), /gordon_hg38_Y_MT_T2T\.bam/);
  assert.doesNotMatch(yfullSummary({ t2t: true }, "/fixture/gordon_hg38.cram"), /<name>/);
  assert.match(yfullSummary({ t2t: true }, "/allowed/.bam"), /\(_Y_MT_T2T\.bam\)/);
  assert.doesNotMatch(yfullSummary({ t2t: true }, "/allowed/.bam"), /<name>/);

  // When T2T is unchecked, the summary matches the non-T2T output filename and scope rather than promising T2T.
  assert.match(yfullSummary({ t2t: false }, ""), /<name>_Y_MT\.bam/);
  assert.doesNotMatch(yfullSummary({ t2t: false }, ""), /_T2T\.bam/);
  assert.match(yfullSummary({ t2t: false }, "/fixture/gordon_hg38.cram"), /gordon_hg38_Y_MT\.bam/);
  assert.doesNotMatch(yfullSummary({ t2t: false }, "/fixture/gordon_hg38.cram"), /_T2T\.bam|T2T CHM13/);
  assert.match(
    yfullSummary({ t2t: false, y_scope: "associated" }, "/fixture/gordon_hg38.cram"),
    /gordon_hg38_Y_MT_associated\.bam/
  );

  assert.match(yfullT2tHelp(""), /<name>_Y_MT_T2T\.bam/);
  assert.match(yfullT2tHelp("/fixture/gordon_hg38.cram"), /gordon_hg38_Y_MT_T2T\.bam/);
  assert.doesNotMatch(yfullT2tHelp("/fixture/gordon_hg38.cram"), /<name>/);
  assert.match(yfullT2tHelp("/allowed/.bam"), /_Y_MT_T2T\.bam/);
  assert.doesNotMatch(yfullT2tHelp("/allowed/.bam"), /<name>/);

  setLocale("de");
  assert.equal(
    yfullOutputPreview({ t2t: true }, "/fixture/gordon_hg38.cram"),
    "YFull-Upload-BAM (gordon_hg38_Y_MT_T2T.bam)"
  );
  assert.match(yfullSummary({ t2t: true }, "/fixture/gordon_hg38.cram"), /gordon_hg38_Y_MT_T2T\.bam/);
  assert.doesNotMatch(yfullSummary({ t2t: true }, "/fixture/gordon_hg38.cram"), /<Name>/);
  assert.match(yfullSummary({ t2t: false }, "/fixture/gordon_hg38.cram"), /gordon_hg38_Y_MT\.bam/);
  assert.doesNotMatch(yfullSummary({ t2t: false }, "/fixture/gordon_hg38.cram"), /_T2T\.bam/);
  assert.equal(
    message("next.ui.tools.trioSources.role-file-path", { role: message("next.data.recipe.child") }),
    "Dateipfad für Kind"
  );
  setLocale("fr");
  assert.equal(
    message("next.ui.tools.trioSources.role-file-path", { role: message("next.data.recipe.child") }),
    "Chemin du fichier pour Enfant"
  );
  setLocale("pt-BR");
  assert.equal(
    message("next.ui.tools.trioSources.role-file-path", { role: message("next.data.recipe.child") }),
    "Caminho do arquivo para Criança"
  );
});
