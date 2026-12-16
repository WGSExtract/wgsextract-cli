import assert from "node:assert/strict";
import test from "node:test";
import { canRerun } from "../src/jobs/recovery.ts";
import { setLocale } from "../src/locale.ts";
import type { Description } from "../src/tools/api.ts";
import { buildDestructivePlan, needsDestructiveConfirmation } from "../src/tools/destructive-confirm.ts";

function op(name: string, properties: Description["params"]["properties"], destructive = true): Description {
  return {
    op: name,
    kind: "job",
    summary: `Run ${name}`,
    destructive,
    params: { properties },
  };
}

test("#2195: destructive confirmation is driven by the op-level schema flag, not a hard-coded list", () => {
  assert.equal(needsDestructiveConfirmation(op("custom/remove", {}, true)), true);
  assert.equal(needsDestructiveConfirmation(op("reads/unindex", {}, true)), true);
  assert.equal(needsDestructiveConfirmation(op("reads/unindex", {}, false)), false);
  assert.equal(needsDestructiveConfirmation(op("reads/index", {}, false)), false);
  assert.equal(needsDestructiveConfirmation(undefined), false);
  assert.equal(needsDestructiveConfirmation(op("reads/unindex", {}, true), true), false);
  const refIndexOp = op("ref/index", { ref: { type: "string" }, delete: { type: "boolean" } }, true);
  assert.equal(needsDestructiveConfirmation(refIndexOp, false, { ref: "/ref/hs38.fa" }), false);
  assert.equal(
    needsDestructiveConfirmation(refIndexOp, false, { ref: "/ref/hs38.fa", dense_sa: true, list_files: true }),
    false
  );
  assert.equal(
    needsDestructiveConfirmation(refIndexOp, false, { ref: "/ref/hs38.fa", dense_sa: true, delete: true }),
    true
  );
});

test("#2195: canRerun blocks destructive operations and server-flagged destructive jobs", () => {
  for (const destructiveOp of [
    "reads/unindex",
    "vcf/unindex",
    "library/facts/unset",
    "bam/remove-source",
    "ref/remove",
    "vep/delete",
    "library/remove",
  ]) {
    assert.equal(canRerun({ op: destructiveOp }), false);
  }
  assert.equal(canRerun({ op: "ref/gene-map", destructive: true }), false);
  assert.equal(canRerun({ op: "ref/gene-map" }), true);
  assert.equal(canRerun({ op: "reads/index" }), true);
});

test("#2195: buildDestructivePlan uses server-derived removal_targets instead of inferring from extensions", () => {
  setLocale("en");

  // CRAM content named sample.bam: server detects CRAM and returns sample.crai, not sample.bai/sample.csi.
  const cramAsBamPlan = buildDestructivePlan(
    op("reads/unindex", { input: { type: "string", format: "path" } }),
    { input: "/fixture/sample.bam" },
    "Remove alignment index",
    ["sample.bam.crai", "sample.crai", "sample.bam.bai", "sample.bam.csi"]
  );
  assert.equal(cramAsBamPlan.title, "Confirm: Remove alignment index");
  assert.deepEqual(cramAsBamPlan.targets, [{ label: "Selected file", value: "/fixture/sample.bam" }]);
  assert.deepEqual(cramAsBamPlan.items, ["sample.bam.crai", "sample.crai", "sample.bam.bai", "sample.bam.csi"]);
  assert.equal(cramAsBamPlan.codeItems, true);

  // BAM content named other.cram: server detects BAM and returns other.bai/other.csi, not other.crai.
  const bamAsCramPlan = buildDestructivePlan(
    op("reads/unindex", { input: { type: "string", format: "path" } }),
    { input: "/fixture/other.cram" },
    "Remove alignment index",
    ["other.cram.csi", "other.csi", "other.cram.bai", "other.bai", "other.cram.crai"]
  );
  assert.deepEqual(bamAsCramPlan.items, [
    "other.cram.csi",
    "other.csi",
    "other.cram.bai",
    "other.bai",
    "other.cram.crai",
  ]);

  // Without server targets, does not fabricate extension-inferred short filenames.
  const fallbackBam = buildDestructivePlan(
    op("reads/unindex", { input: { type: "string", format: "path" } }),
    { input: "/fixture/sample.bam" },
    "Remove alignment index"
  );
  assert.deepEqual(fallbackBam.items, [".bai", ".crai", ".csi"]);

  const vcfPlan = buildDestructivePlan(
    op("vcf/unindex", { vcf_input: { type: "string", format: "path" } }),
    { vcf_input: "/fixture/calls.vcf.gz" },
    "Remove variant index",
    ["calls.vcf.gz.tbi", "calls.vcf.gz.csi", "calls.vcf.tbi", "calls.vcf.csi"]
  );
  assert.deepEqual(vcfPlan.targets, [{ label: "Selected file", value: "/fixture/calls.vcf.gz" }]);
  assert.deepEqual(vcfPlan.items, ["calls.vcf.gz.tbi", "calls.vcf.gz.csi", "calls.vcf.tbi", "calls.vcf.csi"]);

  const sampleFilePlan = buildDestructivePlan(
    op("library/facts/unset", {
      input: { type: "string", format: "path" },
      workspace: { type: "string", format: "path", "x-ui-path-kind": "directory" },
      sex: { type: "boolean" },
      platform: { type: "boolean" },
    }),
    { input: "/fixture/sample.bam", workspace: "/fixture", sex: true, platform: true },
    "Clear overrides"
  );
  assert.deepEqual(sampleFilePlan.targets, [
    { label: "Selected file", value: "/fixture/sample.bam" },
    { label: "Selected folder", value: "/fixture" },
  ]);
  assert.deepEqual(sampleFilePlan.items, ["Saved sex override", "Saved sequencing platform override"]);
  assert.equal(sampleFilePlan.codeItems, false);

  const sampleFolderPlan = buildDestructivePlan(
    op("library/facts/unset", {
      workspace: { type: "string", format: "path", "x-ui-path-kind": "directory" },
      sex: { type: "boolean" },
    }),
    { workspace: "/fixture", sex: true },
    "Clear overrides"
  );
  assert.deepEqual(sampleFolderPlan.targets, [{ label: "Selected folder", value: "/fixture" }]);
  assert.deepEqual(sampleFolderPlan.items, ["Saved sex override"]);
  assert.match(sampleFolderPlan.lead, /folder-wide/i);

  const genericPlan = buildDestructivePlan(
    op("vep/delete", {
      vep_cache: { type: "string", format: "path", "x-ui-path-kind": "directory" },
      assembly: { type: "string", "x-ui-label": "Assembly" },
      delete: { type: "boolean", "x-ui-label": "Delete files" },
      network: { type: "string" },
    }),
    { vep_cache: "/cache/vep", assembly: "GRCh38", delete: true, network: "off" }
  );
  assert.equal(genericPlan.confirmLabel, "Confirm removal");
  assert.deepEqual(genericPlan.targets, [{ label: "Selected folder", value: "/cache/vep" }]);
  assert.deepEqual(genericPlan.items, ["Assembly: GRCh38", "Delete files"]);
});

test("#2195: destructive confirmation copy is localized in all four locales", () => {
  const bamOp = op("reads/unindex", { input: { type: "string", format: "path" } });
  const expected = [
    ["en", "Selected file", "Cancel"],
    ["de", "Ausgewählte Datei", "Abbrechen"],
    ["fr", "Fichier sélectionné", "Annuler"],
    ["pt-BR", "Arquivo selecionado", "Cancelar"],
  ] as const;
  try {
    for (const [locale, fileLabel, cancelLabel] of expected) {
      setLocale(locale);
      const plan = buildDestructivePlan(bamOp, { input: "/fixture/sample.bam" }, "Remove");
      assert.equal(plan.targets[0]?.label, fileLabel);
      assert.equal(plan.cancelLabel, cancelLabel);
      assert.doesNotMatch(plan.title, /%\{/);
    }
  } finally {
    setLocale("en");
  }
});
