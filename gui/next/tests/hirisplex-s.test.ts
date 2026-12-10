import assert from "node:assert/strict";
import test from "node:test";
import { acceptsHirisPlex, hirisplexCoverage, hirisplexRequest } from "../src/guided/hirisplex-s.ts";

const defaults = { outdir: "", ref: "", build: "", sample: "", minDepth: "" };

test("HIrisPlex-S sends only applicable schema fields and always runs offline", () => {
  const options = {
    outdir: " /exports ",
    ref: "/refs/genome.fa",
    build: "GRCh38",
    sample: " sample-A ",
    minDepth: "0",
  };
  assert.deepEqual(hirisplexRequest(" /lab/joint.gvcf.bgz ", options), {
    input: "/lab/joint.gvcf.bgz",
    network: "off",
    outdir: "/exports",
    build: "GRCh38",
    sample: "sample-A",
    min_dp: 0,
  });
  assert.deepEqual(hirisplexRequest("/lab/source.cram", options), {
    input: "/lab/source.cram",
    network: "off",
    outdir: "/exports",
    build: "GRCh38",
    ref: "/refs/genome.fa",
    min_dp: 0,
  });
  for (const name of ["kit.zip", "consensus.dfna.gz"]) {
    assert.deepEqual(hirisplexRequest(`/lab/${name}`, options), {
      input: `/lab/${name}`,
      network: "off",
      outdir: "/exports",
      build: "GRCh38",
    });
  }
  assert.equal(acceptsHirisPlex("/lab/anything.fastq.gz"), false);
  assert.equal(hirisplexRequest("https://example.org/file.vcf", defaults), undefined);
  assert.equal(hirisplexRequest("/lab/source.cram", { ...defaults, minDepth: "251" }), undefined);
  assert.equal(hirisplexRequest("/lab/source.bcf", { ...defaults, minDepth: "1.5" }), undefined);
});

test("HIrisPlex-S sends the API build value for T2T CHM13 v2.0", () => {
  const input = "/lab/source.vcf";
  assert.deepEqual(hirisplexRequest(input, { ...defaults, build: "CHM13v2.0" }), {
    input,
    network: "off",
    build: "CHM13v2.0",
  });
  assert.equal(hirisplexRequest(input, { ...defaults, build: "T2T CHM13 v2.0" }), undefined);
});

test("HIrisPlex-S coverage separates missing and low-coverage markers without inventing data", () => {
  const metrics = { called_markers: 39, total_markers: 41 };
  const details = { missing_markers: ["rs12203592"], low_coverage_markers: ["rs12913832"] };
  assert.deepEqual(hirisplexCoverage({ metrics, details }), {
    called: 39,
    total: 41,
    missing: ["rs12203592"],
    low: ["rs12913832"],
  });
  assert.equal(hirisplexCoverage({ metrics }), undefined);
  assert.equal(hirisplexCoverage({ metrics: { ...metrics, called_markers: 41 }, details }), undefined);
});
