import assert from "node:assert/strict";
import test from "node:test";
import { acceptsHirisPlex, hirisplexCoverage, hirisplexRequest } from "../src/guided/hirisplex-s.ts";
import type { InputSchema } from "../src/tools/schema.ts";

const schema: InputSchema = {
  properties: {
    input: { type: "string", format: "path" },
    outdir: { type: "string", format: "path" },
    ref: { type: "string", format: "path" },
    build: { type: "string" },
    sample: { type: "string" },
    min_dp: { type: "integer" },
    network: { type: "string", enum: ["full", "low", "off"] },
    allow_large_download: { type: "boolean" },
  },
  required: ["input"],
};

const defaults = { outdir: "", ref: "", build: "", sample: "", minDepth: "" };

test("HIrisPlex-S sends only applicable schema fields and always runs offline", () => {
  const options = {
    outdir: " /exports ",
    ref: "/refs/genome.fa",
    build: "GRCh38",
    sample: " sample-A ",
    minDepth: "0",
  };
  assert.deepEqual(hirisplexRequest(schema, " /lab/joint.gvcf.bgz ", options), {
    input: "/lab/joint.gvcf.bgz",
    network: "off",
    outdir: "/exports",
    build: "GRCh38",
    sample: "sample-A",
    min_dp: 0,
  });
  assert.deepEqual(hirisplexRequest(schema, "/lab/source.cram", options), {
    input: "/lab/source.cram",
    network: "off",
    outdir: "/exports",
    build: "GRCh38",
    ref: "/refs/genome.fa",
    min_dp: 0,
  });
  for (const name of ["kit.zip", "consensus.dfna.gz"]) {
    assert.deepEqual(hirisplexRequest(schema, `/lab/${name}`, options), {
      input: `/lab/${name}`,
      network: "off",
      outdir: "/exports",
      build: "GRCh38",
    });
  }
  assert.equal(acceptsHirisPlex("/lab/anything.fastq.gz"), false);
  assert.equal(hirisplexRequest(schema, "https://example.org/file.vcf", defaults), undefined);
  assert.equal(hirisplexRequest(schema, "/lab/source.cram", { ...defaults, minDepth: "251" }), undefined);
  assert.equal(hirisplexRequest(schema, "/lab/source.bcf", { ...defaults, minDepth: "1.5" }), undefined);
});

test("HIrisPlex-S sends the API build value for T2T CHM13 v2.0", () => {
  const input = "/lab/source.vcf";
  assert.deepEqual(hirisplexRequest(schema, input, { ...defaults, build: "CHM13v2.0" }), {
    input,
    network: "off",
    build: "CHM13v2.0",
  });
  assert.equal(hirisplexRequest(schema, input, { ...defaults, build: "T2T CHM13 v2.0" }), undefined);
});

test("HIrisPlex-S omits options absent from the schema and requires offline support", () => {
  const input = "/lab/source.vcf";
  const options = { ...defaults, minDepth: "12" };
  const { input: source, network } = schema.properties;
  assert.ok(source && network);
  assert.deepEqual(hirisplexRequest({ properties: { input: source, network } }, input, options), {
    input,
    network: "off",
  });
  assert.equal(hirisplexRequest({ properties: { input: source } }, input, options), undefined);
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
