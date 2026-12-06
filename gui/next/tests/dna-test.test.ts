import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { analyses } from "../src/batch/analyses.ts";
import {
  defaultDnaOptions,
  dnaRequest,
  filterEnabledFormats,
  microarrayFormatSpecs,
  presetSelection,
  recommendedMicroarrayFormats,
  type DnaOptions,
} from "../src/guided/dna-test.ts";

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
      controls?: Array<{ id: string; options?: Array<{ id: string; selected?: boolean }> }>;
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
    recommendedMicroarrayFormats,
    control.options.filter((option) => option.selected).map((option) => option.id)
  );
  assert.deepEqual(recommendedMicroarrayFormats, ["all", "23andme_v5", "23andme_v35"]);
  assert.deepEqual(defaultDnaOptions.selected, ["all", "23andme_v5", "23andme_v35"]);
});

test("#2201: presets select Recommended, All (excluding uninstalled AADR 2M), and None", () => {
  assert.deepEqual(presetSelection("recommended", { aadr2mInstalled: false }), ["all", "23andme_v5", "23andme_v35"]);
  assert.deepEqual(presetSelection("recommended", { aadr2mInstalled: true }), ["all", "23andme_v5", "23andme_v35"]);
  assert.deepEqual(presetSelection("none", { aadr2mInstalled: true }), []);

  const without2m = presetSelection("all", { aadr2mInstalled: false });
  assert.equal(without2m.length, 33);
  assert.ok(without2m.includes("aadr_ho"));
  assert.ok(without2m.includes("aadr_1240k"));
  assert.ok(!without2m.includes("aadr_2m"));

  const with2m = presetSelection("all", { aadr2mInstalled: true });
  assert.equal(with2m.length, 34);
  assert.ok(with2m.includes("aadr_2m"));
});

test("DNA-test export uses canonical format order and never opts into downloads", () => {
  assert.deepEqual(dnaRequest(options), {
    input: "/samples/input.vcf.gz",
    formats: "all,myheritage_v3",
    download: false,
    call_reasons: false,
    sample: "S2",
  });
  assert.deepEqual(
    dnaRequest({ ...options, input: "C:\\genomes\\input.cram", quality: 0, depth: null, reasons: true }),
    {
      input: "C:\\genomes\\input.cram",
      formats: "all,myheritage_v3",
      download: false,
      call_reasons: true,
      min_gq: 0,
    }
  );
  assert.deepEqual(dnaRequest({ input: "/samples/default.bam", ...defaultDnaOptions }), {
    input: "/samples/default.bam",
    formats: "all,23andme_v5,23andme_v35",
    download: false,
    call_reasons: false,
  });
});

test("#2201: AADR opt-in emits bundled panels offline, gates AADR 2M, and includes AADR metadata only when selected", () => {
  assert.deepEqual(
    dnaRequest({
      ...options,
      selected: ["aadr_1240k", "aadr_ho", "aadr_2m"],
      aadrSampleId: "sample_01",
      aadrSex: "F",
      aadr2mInstalled: false,
    }),
    {
      input: "/samples/input.vcf.gz",
      formats: "aadr_ho,aadr_1240k",
      download: false,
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
    download: false,
    call_reasons: false,
    sample: "S2",
  });
  assert.deepEqual(filterEnabledFormats(["aadr_2m", "23andme_v5"], { aadr2mInstalled: false }), ["23andme_v5"]);
  const nonAadr = dnaRequest({ ...options, aadrSampleId: "ignored", aadrSex: "M" });
  assert.equal(nonAadr?.aadr_sample_id, undefined);
  assert.equal(nonAadr?.aadr_sex, undefined);
});

test("#2201: batch microarray analysis uses the shared Classic recommended preset", () => {
  const microarray = analyses.find((recipe) => recipe.op === "microarray");
  assert.ok(microarray);
  assert.deepEqual(microarray.params("/samples/person.bam"), {
    input: "/samples/person.bam",
    formats: "all,23andme_v5,23andme_v35",
    download: false,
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
