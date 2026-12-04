import assert from "node:assert/strict";
import test from "node:test";
import { collectParams, groupedFields, type InputSchema } from "../src/tools/schema.ts";
import { compatibleFile, primaryInputs, repairDraft, repairTarget } from "../src/tools/context.ts";
import type { GenomeFile } from "../src/library.ts";
import { catalog } from "../src/tools/catalog.ts";
import { recipeErrors, recipeFor, resolveRows, scoresOp } from "../src/tools/recipes.ts";

const schema: InputSchema = {
  required: ["input"],
  "x-ui-groups": [{ id: "aligner", label: "Aligner" }, { id: "resources", label: "Resources" }],
  properties: {
    input: { type: "string", format: "path", "x-ui-group": "future" },
    aligner: { type: "string", enum: ["auto", "example"], default: "auto", "x-ui-group": "aligner" },
    gpu: { type: ["boolean", "null"], "x-ui-group": "aligner", "x-ui-advanced": true },
    threads: { type: "integer", minimum: 1, "x-ui-group": "resources", "x-ui-order": 2 },
    lanes: { type: "array", items: { type: "string", format: "path" }, minItems: 2 },
  },
};

test("#2006: unknown groups keep required fields reachable and advanced is optional", () => {
  const sections = groupedFields(schema);
  assert.deepEqual(sections.map((section) => [section.label, section.fields.map((field) => field.name)]), [
    ["Essentials", ["input"]], ["Aligner", ["aligner", "gpu"]], ["Resources", ["threads"]], ["Options", ["lanes"]],
  ]);
  assert.equal(sections[1].fields[1].advanced, true);
});

test("#2006: defaults stay omitted while explicit false and arrays retain their types", () => {
  const result = collectParams(schema, { input: "/example/read.bam", gpu: false, threads: "4", lanes: "/r 1\n/r 2", unexpected: "ignored" });
  assert.deepEqual({ ...result.params }, { input: "/example/read.bam", gpu: false, threads: 4, lanes: ["/r 1", "/r 2"] });
  assert.deepEqual(Object.keys(result.errors), []);
  const invalid = collectParams(schema, { threads: "0", lanes: "/r1" });
  assert.deepEqual(Object.keys(invalid.errors).sort(), ["input", "lanes", "threads"]);
});

test("#1992: a variant table uses the compatible VCF field, not the inherited alignment field", () => {
  const params: InputSchema = { properties: {
    input: { type: "string", format: "path" },
    vcf_input: { type: "string", format: "path" },
  } };
  const file: GenomeFile = { id: "sample", name: "fixture.g.vcf.gz", location: "/fixture/fixture.g.vcf.gz",
    tag: "gVCF", size_gb: 1, status: "ready" };
  const [field] = primaryInputs("vcf/table", params);
  assert.equal(field?.name, "vcf_input");
  assert.ok(compatibleFile(file, "vcf/table", "vcf_input"));
  assert.equal(compatibleFile(file, "info", "input"), false);
  assert.equal(compatibleFile({ ...file, status: "being_made" }, "vcf/table", "vcf_input"), false);
});

test("#2062: prefill distinguishes source alignments, calls and optional FASTQ overrides", () => {
  const path = { type: "string", format: "path" };
  const file = (tag: string): GenomeFile => ({
    id: tag, name: "fixture", location: "/fixture/source", tag, size_gb: 1, status: "ready",
  });
  const field = (op: string, tag: string, names = ["input"]) => primaryInputs(op, {
    properties: Object.fromEntries(names.map((name) => [name, path])),
  })
    .find(({ name }) => compatibleFile(file(tag), op, name))?.name;
  const alignment = ["input", "r1", "r2"];
  const imputation = ["input", "vcf_input"];
  assert.equal(field("align", "FASTQ", alignment), "r1");
  assert.equal(field("align", "BAM", alignment), "r1");
  assert.equal(field("align", "CRAM", alignment), "r1");
  assert.equal(compatibleFile(file("CRAM"), "align", "r2"), false);
  assert.equal(field("realign", "BAM", alignment), "input");
  assert.equal(field("realign", "FASTQ", alignment), undefined);
  assert.equal(field("vcf/deepvariant", "CRAM"), "input");
  assert.equal(field("vcf/phase", "VCF", imputation), undefined);
  assert.equal(field("extract/mito-vcf", "BAM"), "input");
  assert.equal(field("extract/ydna-vcf", "VCF"), undefined);
  assert.equal(field("vcf/impute", "BAM", imputation), "input");
  assert.equal(field("vcf/impute", "VCF", imputation), "vcf_input");
});

test("#1992: an index repair fills the typed field without putting the affected path in the link", () => {
  const path = "/fixture/private-reads.bam";
  const target = repairTarget({ code: "index_missing", repair_op: "bam/index", message: "", path }, "vcf/call");
  assert.ok(target);
  assert.ok(!target.href.includes(path));
  assert.match(target.href, /^#tools\/sort-index\?/);
  const query = new URLSearchParams(target.href.split("?")[1]);
  target.remember?.();
  assert.deepEqual(repairDraft("bam/index", query.get("repair"), schema), { name: "input", value: path });
  assert.equal(repairDraft("bam/sort", query.get("repair"), schema), undefined);
  const second = repairTarget({ code: "index_missing", repair_op: "bam/index", message: "", path: "/fixture/other.bam" }, "vcf/call");
  second?.remember?.();
  assert.equal(repairDraft("bam/index", query.get("repair"), schema), undefined);
});

test("#1992: catalog operations keep required inputs accessible even when a server adds fields", () => {
  for (const { slug, ops } of catalog) for (const op of ops) assert.ok(recipeFor(op, slug), `${slug}: ${op}`);
  const description: InputSchema = { required: ["future_input"], properties: {
    future_input: { type: "string", format: "path", "x-ui-advanced": true },
    network: { type: "string" }, allow_large_download: { type: "boolean" },
  } };
  const [future] = resolveRows(description, recipeFor("vcf/deepvariant", "deepvariant"));
  assert.equal(future?.name, "future_input");
  assert.equal(future?.advanced, false);
  assert.ok(!resolveRows(description).some(({ name }) => name === "network" || name === "allow_large_download"));
});

test("#1992: an empty score checklist cannot silently start the server’s default annotation chain", () => {
  const chain: InputSchema = { properties: {
    annotations: { type: "string", default: "clinvar,revel,phylop,gnomad,vep" },
  } };
  assert.ok(recipeErrors(scoresOp, "scores", chain, {}).annotations);
  assert.ok(recipeErrors(scoresOp, "scores", chain, { annotations: "" }).annotations);
  assert.deepEqual(recipeErrors(scoresOp, "scores", chain, { annotations: "gnomad,revel" }), {});
  assert.deepEqual(recipeErrors(scoresOp, "annotation-chain", chain, {}), {});
});
