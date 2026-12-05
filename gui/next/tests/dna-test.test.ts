import assert from "node:assert/strict";
import test from "node:test";
import { dnaRequest, type DnaOptions } from "../src/guided/dna-test.ts";

const options: DnaOptions = {
  input: "/samples/input.vcf.gz",
  selected: ["myheritage", "all"],
  chip: "myheritage_v3",
  strand: "",
  sample: "S2",
  reasons: false,
};

test("DNA-test export uses the selected chip and never opts into downloads", () => {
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
