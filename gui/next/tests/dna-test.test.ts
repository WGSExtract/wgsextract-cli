import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { analyses } from "../src/batch/analyses.ts";
import {
  AADR_FILES_PER_PANEL,
  AADR_SAMPLE_ID_PATTERN,
  aadrInstallOutcome,
  aadrSampleIdError,
  acceptsDna,
  defaultDnaOptions,
  dnaRequest,
  filterEnabledFormats,
  isDfasta,
  microarrayFormatSpecs,
  microarrayOutputPreview,
  microarrayResourceError,
  presetSelection,
  recommendedMicroarrayFormats,
  referenceResourceRevision,
  unavailableFormats,
  type DnaOptions,
} from "../src/guided/dna-test.ts";
import { combinedKitOmission } from "../src/guided/microarray-formats.ts";

const options: DnaOptions = {
  input: "/samples/input.vcf.gz",
  selected: ["myheritage_v3", "all"],
  strand: "",
  sample: "S2",
  reasons: false,
};

test("#2201: format matrix and Recommended preset match Classic dna-test-files.json", () => {
  const classic = JSON.parse(
    readFileSync(new URL("../../examples/WGSExtract/pages/dna-test-files.json", import.meta.url), "utf8")
  ) as {
    sections: Array<{
      controls?: Array<{ id: string; options?: Array<{ id: string; selected?: boolean; footnote?: string }> }>;
    }>;
  };
  const control = classic.sections
    .flatMap((section) => section.controls ?? [])
    .find((item) => item.id === "microarray_formats");
  assert.ok(control?.options?.length);
  assert.deepEqual(
    microarrayFormatSpecs.map((spec) => spec.id),
    control.options.map((option) => option.id)
  );
  assert.deepEqual(
    Object.fromEntries(
      microarrayFormatSpecs.flatMap((spec) => ("footnote" in spec && spec.footnote ? [[spec.id, spec.footnote]] : []))
    ),
    Object.fromEntries(
      control.options.filter((option) => option.footnote).map((option) => [option.id, option.footnote])
    )
  );
  assert.deepEqual(
    recommendedMicroarrayFormats,
    control.options.filter((option) => option.selected).map((option) => option.id)
  );
  assert.deepEqual(recommendedMicroarrayFormats, ["all", "23andme_v5", "23andme_v35"]);
  assert.deepEqual(defaultDnaOptions.selected, ["all", "23andme_v5", "23andme_v35"]);
});

test("#2692: 23andMe v2 is labeled v2 (Build 36) and non-GRCh37 footnotes match CLI formats.py", () => {
  const byId = new Map(microarrayFormatSpecs.map((spec) => [spec.id, spec]));
  assert.equal(byId.get("23andme_v2")?.version, "v2");

  const cliSource = readFileSync(
    new URL("../../../src/wgsextract_cli/core/microarray/formats.py", import.meta.url),
    "utf8"
  );
  const buildToFootnote: Record<string, string> = { NCBI36: "build36", GRCh38: "build38" };
  const templateBuildByName = new Map<string, string>();
  for (const [, templateName, build] of cliSource.matchAll(/"([^"]+)":\s*\{[^}]*"build":\s*"(NCBI36|GRCh38)"/g)) {
    const mapped = build ? buildToFootnote[build] : undefined;
    if (templateName && mapped) templateBuildByName.set(templateName, mapped);
  }
  const aliasBlock = cliSource.match(/FORMAT_ALIASES\s*=\s*\{([\s\S]*?)\n\}/)?.[1] ?? "";
  const templateByCliId = new Map<string, string>();
  for (const [, cliId, templateName] of aliasBlock.matchAll(/"([^"]+)":\s*"([^"]+)"/g)) {
    if (cliId && templateName) templateByCliId.set(cliId, templateName);
  }
  assert.ok(templateBuildByName.size > 0 && templateByCliId.size > 0);

  const expectedFromCli = Object.fromEntries(
    microarrayFormatSpecs.flatMap((spec) => {
      const target = templateByCliId.get(spec.id);
      const footnote = target ? templateBuildByName.get(target) : undefined;
      return footnote ? [[spec.id, footnote]] : [];
    })
  );
  const actualFootnotes = Object.fromEntries(
    microarrayFormatSpecs.flatMap((spec) => ("footnote" in spec && spec.footnote ? [[spec.id, spec.footnote]] : []))
  );
  assert.deepEqual(actualFootnotes, expectedFromCli);
  assert.equal(actualFootnotes["23andme_v2"], "build36");
  assert.equal(actualFootnotes.selfdecode, "build38");
});

test("#2907: Select recommended selects exactly the formats marked recommended in the matrix", () => {
  const recommended = microarrayFormatSpecs
    .filter((spec) => "recommended" in spec && spec.recommended)
    .map((spec) => spec.id);
  for (const aadr2mInstalled of [false, true]) {
    assert.deepEqual(presetSelection("recommended", { aadr2mInstalled }), recommended);
  }
});

test("#2526: combinedKitOmission uses the matching estimate and qualifies unknown retention", () => {
  const formats = ["all", "aadr_1240k"];
  assert.equal(combinedKitOmission(formats, true), undefined);
  assert.equal(combinedKitOmission(formats, false), "CombinedKit v5 won’t be saved in this AADR export.");
  assert.equal(
    combinedKitOmission(formats),
    "CombinedKit v5 isn’t saved with an AADR panel, except for CHM13/T2T inputs."
  );
  assert.equal(combinedKitOmission(["all"], false), undefined);
  assert.equal(combinedKitOmission(["aadr_1240k"], false), undefined);
});

test("#2526: microarrayOutputPreview includes the implicit CombinedKit only when retained beside AADR", () => {
  const formats = ["aadr_ho"];
  const retained = microarrayOutputPreview(formats, true);
  assert.equal(retained.retainsCombinedKit, true);
  assert.deepEqual(retained.kitFiles, ["CombinedKit v5"]);
  assert.equal(retained.totalFiles, 7);
  assert.equal(microarrayOutputPreview(formats, false).totalFiles, 6);
  assert.equal(microarrayOutputPreview(formats).totalFiles, 6);
});

test("#2201: presets select Recommended, All (excluding uninstalled AADR 2M), and None", () => {
  assert.deepEqual(presetSelection("recommended", { aadr2mInstalled: false }), ["all", "23andme_v5", "23andme_v35"]);
  assert.deepEqual(presetSelection("recommended", { aadr2mInstalled: true }), ["all", "23andme_v5", "23andme_v35"]);
  assert.deepEqual(presetSelection("none", { aadr2mInstalled: true }), []);

  const without2m = presetSelection("all", { aadr2mInstalled: false });
  assert.equal(without2m.length, 31);
  assert.ok(!without2m.includes("aadr_ho"));
  assert.ok(!without2m.includes("aadr_1240k"));
  assert.ok(!without2m.includes("aadr_2m"));

  const with2m = presetSelection("all", { aadr2mInstalled: true });
  assert.equal(with2m.length, 34);
  assert.ok(with2m.includes("aadr_ho"));
  assert.ok(with2m.includes("aadr_1240k"));
  assert.ok(with2m.includes("aadr_2m"));
});

test("DNA-test export uses canonical format order and never opts into downloads", () => {
  assert.deepEqual(dnaRequest(options), {
    input: "/samples/input.vcf.gz",
    formats: "all,myheritage_v3",
    call_reasons: false,
    sample: "S2",
  });
  assert.deepEqual(
    dnaRequest({ ...options, input: "C:\\genomes\\input.cram", quality: 0, depth: null, reasons: true }),
    {
      input: "C:\\genomes\\input.cram",
      formats: "all,myheritage_v3",
      call_reasons: true,
      min_gq: 0,
    }
  );
  assert.deepEqual(dnaRequest({ input: "/samples/default.bam", ...defaultDnaOptions }), {
    input: "/samples/default.bam",
    formats: "all,23andme_v5,23andme_v35",
    call_reasons: false,
  });
  for (const path of ["/samples/sample.dfna", "/samples/sample.dfna.gz", "/samples/sample.dfna.bgz"]) {
    assert.equal(isDfasta(path), true, path);
    assert.equal(acceptsDna(path), true, path);
    assert.deepEqual(
      dnaRequest({ ...options, input: path, quality: 30, depth: 15, sample: "Ignored" }),
      {
        input: path,
        formats: "all,myheritage_v3",
        call_reasons: false,
      },
      path
    );
  }
});

test("#2201: AADR opt-in gates all AADR panels (HO, 1240K, 2M) and includes AADR metadata only when selected", () => {
  assert.equal(
    dnaRequest({
      ...options,
      selected: ["aadr_1240k", "aadr_ho", "aadr_2m"],
      aadrSampleId: "sample_01",
      aadrSex: "F",
      aadr2mInstalled: false,
    }),
    undefined
  );
  assert.deepEqual(
    dnaRequest({
      ...options,
      selected: ["aadr_1240k", "aadr_ho", "aadr_2m"],
      aadrSampleId: "sample_01",
      aadrSex: "F",
      aadr2mInstalled: true,
    }),
    {
      input: "/samples/input.vcf.gz",
      formats: "aadr_ho,aadr_1240k,aadr_2m",
      call_reasons: false,
      sample: "S2",
      aadr_sample_id: "sample_01",
      aadr_sex: "F",
    }
  );
  assert.equal(dnaRequest({ ...options, selected: ["aadr_2m"], aadr2mInstalled: false }), undefined);
  assert.deepEqual(dnaRequest({ ...options, selected: ["aadr_2m"], aadr2mInstalled: true }), {
    input: "/samples/input.vcf.gz",
    formats: "aadr_2m",
    call_reasons: false,
    sample: "S2",
  });
  assert.deepEqual(filterEnabledFormats(["aadr_2m", "23andme_v5"], { aadr2mInstalled: false }), ["23andme_v5"]);
  assert.deepEqual(
    filterEnabledFormats(["AADR_2M", "aadr-2m", "aadr_1240k+ho", "aadr_1240k_ho", "23andme_v5"], {
      aadr2mInstalled: false,
    }),
    ["23andme_v5"]
  );
  assert.deepEqual(
    unavailableFormats(["23andme_v5", "aadr_2m", "AADR-2M", "aadr_1240k+ho", "aadr_1240k_ho"], {
      aadr2mInstalled: false,
    }),
    ["aadr_2m", "AADR-2M", "aadr_1240k+ho", "aadr_1240k_ho"]
  );
  assert.deepEqual(unavailableFormats(["aadr_2m", "aadr_1240k+ho", "aadr_1240k_ho"], { aadr2mInstalled: true }), []);
  const nonAadr = dnaRequest({ ...options, aadrSampleId: "ignored", aadrSex: "M" });
  assert.equal(nonAadr?.aadr_sample_id, undefined);
  assert.equal(nonAadr?.aadr_sex, undefined);
});

test("#2201: AADR sample label validation matches CLI rule and blocks invalid labels before preflight", () => {
  assert.equal(AADR_SAMPLE_ID_PATTERN.source, "^[A-Za-z0-9][A-Za-z0-9_.-]{0,38}$");
  for (const valid of ["", "   ", "a", "0", "research_01", " sample-1.a ", "A" + "0".repeat(38)]) {
    assert.equal(aadrSampleIdError(valid), undefined, `expected valid: ${JSON.stringify(valid)}`);
  }
  for (const invalid of ["research 01", "-sample", "_sample", ".sample", "a" + "0".repeat(39), "sample/1", "café"]) {
    assert.match(aadrSampleIdError(invalid) ?? "", /1–39 ASCII letters, digits, dots, underscores, or hyphens/);
  }
  assert.equal(
    dnaRequest({ ...options, selected: ["aadr_1240k"], aadrSampleId: "research 01", aadr2mInstalled: true }),
    undefined
  );
  assert.equal(
    dnaRequest({ ...options, selected: ["aadr_1240k"], aadrSampleId: "-bad", aadr2mInstalled: true }),
    undefined
  );
  assert.equal(
    dnaRequest({ ...options, selected: ["aadr_1240k"], aadrSampleId: "a".repeat(40), aadr2mInstalled: true }),
    undefined
  );
  assert.deepEqual(
    dnaRequest({ ...options, selected: ["aadr_1240k"], aadrSampleId: "  research_01  ", aadr2mInstalled: true }),
    {
      input: "/samples/input.vcf.gz",
      formats: "aadr_1240k",
      call_reasons: false,
      sample: "S2",
      aadr_sample_id: "research_01",
    }
  );
  assert.equal(
    dnaRequest({ ...options, selected: ["aadr_1240k"], aadrSampleId: "   ", aadr2mInstalled: true })?.aadr_sample_id,
    undefined
  );
  // Invalid AADR sample label does not block consumer-only exports where AADR metadata is omitted.
  assert.deepEqual(dnaRequest({ ...options, selected: ["23andme_v5"], aadrSampleId: "research 01" }), {
    input: "/samples/input.vcf.gz",
    formats: "23andme_v5",
    call_reasons: false,
    sample: "S2",
  });
});

test("#2201: referenceResourceRevision tracks succeeded reference jobs and ignores probes or active runs", () => {
  assert.equal(referenceResourceRevision([]), "");
  assert.equal(
    referenceResourceRevision([
      { id: "probe-1", op: "ref/status", status: "succeeded" },
      { id: "probe-2", op: "ref/list", status: "succeeded" },
      { id: "running-aadr", op: "data/get", status: "running" },
      { id: "failed-targets", op: "data/get", status: "failed" },
      { id: "export-1", op: "microarray/make", status: "succeeded" },
    ]),
    ""
  );
  const rev = referenceResourceRevision([
    { id: "targets-1", op: "data/get", status: "succeeded" },
    { id: "aadr-2", op: "data/get", status: "succeeded" },
    { id: "lib-3", op: "ref/get", status: "succeeded" },
    { id: "probe-3", op: "ref/status", status: "succeeded" },
  ]);
  assert.equal(rev, "aadr-2,lib-3,targets-1");
  // Order-independent.
  assert.equal(
    referenceResourceRevision([
      { id: "lib-3", op: "ref/get", status: "succeeded" },
      { id: "targets-1", op: "data/get", status: "succeeded" },
      { id: "aadr-2", op: "data/get", status: "succeeded" },
    ]),
    rev
  );
});

test("#2201: output preview models research panels separately and omits CombinedKit v5 beside AADR", () => {
  assert.deepEqual(microarrayOutputPreview([]), {
    kitFiles: [],
    researchPanels: [],
    kitCount: 0,
    researchPanelCount: 0,
    researchFileCount: 0,
    totalFiles: 0,
    retainsCombinedKit: false,
    items: [],
  });

  // Consumer-only selection retains CombinedKit v5 implicitly.
  const singleVendor = microarrayOutputPreview(["23andme_v5"]);
  assert.equal(singleVendor.retainsCombinedKit, true);
  assert.equal(singleVendor.kitCount, 2);
  assert.equal(singleVendor.researchPanelCount, 0);
  assert.equal(singleVendor.totalFiles, 2);
  assert.deepEqual(singleVendor.items, ["23andMe · v5", "CombinedKit v5"]);

  // Explicit CombinedKit v5 is not duplicated.
  const recommended = microarrayOutputPreview([...recommendedMicroarrayFormats]);
  assert.equal(recommended.retainsCombinedKit, true);
  assert.equal(recommended.kitCount, 3);
  assert.deepEqual(recommended.items, ["CombinedKit v5", "23andMe · v5", "23andMe · v3+v5"]);

  // AADR-only omits CombinedKit v5 and counts 6 PLINK/EIGENSTRAT files per panel.
  const aadrOnly = microarrayOutputPreview(["aadr_1240k"]);
  assert.equal(aadrOnly.retainsCombinedKit, false);
  assert.equal(aadrOnly.kitCount, 0);
  assert.equal(aadrOnly.researchPanelCount, 1);
  assert.equal(aadrOnly.researchFileCount, AADR_FILES_PER_PANEL);
  assert.equal(aadrOnly.totalFiles, 6);
  assert.deepEqual(aadrOnly.items, ["AADR · 1240K"]);

  const twoPanels = microarrayOutputPreview(["aadr_ho", "aadr_1240k"]);
  assert.equal(twoPanels.retainsCombinedKit, false);
  assert.equal(twoPanels.kitCount, 0);
  assert.equal(twoPanels.researchPanelCount, 2);
  assert.equal(twoPanels.researchFileCount, 12);
  assert.deepEqual(twoPanels.items, ["AADR · HOv1", "AADR · 1240K"]);

  // Mixed consumer + AADR omits CombinedKit v5 (even if "all" was selected), while keeping CombinedKit v3.
  const mixed = microarrayOutputPreview(["23andme_v5", "aadr_1240k"]);
  assert.equal(mixed.retainsCombinedKit, false);
  assert.equal(mixed.kitCount, 1);
  assert.equal(mixed.researchPanelCount, 1);
  assert.equal(mixed.researchFileCount, 6);
  assert.equal(mixed.totalFiles, 7);
  assert.deepEqual(mixed.items, ["23andMe · v5", "AADR · 1240K"]);

  const mixedWithAll = microarrayOutputPreview(["all", "combined_v3", "23andme_v5", "aadr_1240k"]);
  assert.equal(mixedWithAll.retainsCombinedKit, false);
  assert.equal(mixedWithAll.kitCount, 2);
  assert.equal(mixedWithAll.researchPanelCount, 1);
  assert.deepEqual(mixedWithAll.items, ["CombinedKit v3", "23andMe · v5", "AADR · 1240K"]);
});

test("#2201: AADR 2M install outcomes handle every terminal job state", () => {
  assert.deepEqual(aadrInstallOutcome("succeeded"), { kind: "succeeded" });
  const failed = aadrInstallOutcome("failed");
  assert.equal(failed.kind, "error");
  assert.match(failed.message, /failed/i);
  const cancelled = aadrInstallOutcome("cancelled");
  assert.equal(cancelled.kind, "status");
  assert.match(cancelled.message, /stopped/i);
  const interrupted = aadrInstallOutcome("interrupted");
  assert.equal(interrupted.kind, "error");
  assert.match(interrupted.message, /interrupted/i);
});

test("#2201: batch microarray analysis uses the shared Classic recommended preset", () => {
  const microarray = analyses.find((recipe) => recipe.op === "microarray/make");
  assert.ok(microarray);
  assert.deepEqual(microarray.params("/samples/person.bam"), {
    input: "/samples/person.bam",
    formats: "all,23andme_v5,23andme_v35",
    call_reasons: false,
  });
});

test("DNA-test export refuses empty selections, invalid filters and remote sources", () => {
  assert.equal(dnaRequest({ ...options, selected: [] }), undefined);
  assert.equal(dnaRequest({ ...options, depth: -1 }), undefined);
  assert.equal(dnaRequest({ ...options, input: "//remote/share/input.bam" }), undefined);
  assert.equal(dnaRequest({ ...options, input: "/samples/input.vcf.zip" }), undefined);
});

test("DNA-test export accepts the backend's BGZF VCF extension", () => {
  assert.equal(dnaRequest({ ...options, input: "/samples/input.vcf.bgz" })?.sample, "S2");
  assert.equal(dnaRequest({ ...options, input: "/samples/input.vcf.gbz" }), undefined);
});

test("#2238: microarrayResourceError validates saved format strings and arrays against AADR 2M availability", () => {
  assert.match(microarrayResourceError("23andme_v5,aadr_2m", { aadr2mInstalled: false }) ?? "", /AADR SNP panels/);
  assert.match(microarrayResourceError(["23andme_v5", "AADR-2M"], { aadr2mInstalled: false }) ?? "", /AADR SNP panels/);
  assert.match(
    microarrayResourceError(["23andme_v5", "aadr_1240k+ho"], { aadr2mInstalled: false }) ?? "",
    /AADR SNP panels/
  );
  assert.match(
    microarrayResourceError(["23andme_v5", "aadr_1240k_ho"], { aadr2mInstalled: false }) ?? "",
    /AADR SNP panels/
  );
  assert.match(
    microarrayResourceError("23andme_v5,aadr_2m", { aadr2mInstalled: true, checkFailed: true }) ?? "",
    /Couldn’t check installed data/
  );
  assert.equal(microarrayResourceError("23andme_v5", { aadr2mInstalled: true, checkFailed: true }), undefined);
  assert.equal(microarrayResourceError("23andme_v5,aadr_2m", { aadr2mInstalled: true }), undefined);
  assert.match(microarrayResourceError("23andme_v5,aadr_1240k", { aadr2mInstalled: false }) ?? "", /AADR/);
  assert.equal(microarrayResourceError("23andme_v5,aadr_1240k", { aadr2mInstalled: true }), undefined);
  assert.equal(microarrayResourceError(undefined, { aadr2mInstalled: false }), undefined);
});
