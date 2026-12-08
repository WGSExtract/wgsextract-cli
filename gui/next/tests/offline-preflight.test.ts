import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile, Library } from "../src/library.ts";
import { activeToolDrafts } from "../src/tools/form-validation.ts";
import {
  coveringOnlineOnlyConfirmation,
  onlineOnlyConfirmation,
  onlineOnlyInputs,
} from "../src/tools/offline-preflight.ts";
import type { InputSchema } from "../src/tools/schema.ts";

type LocatedGenomeFile = GenomeFile & { location: string };

const file = (name: string, extra: Partial<GenomeFile> = {}): LocatedGenomeFile => ({
  id: name,
  name,
  tag: "FASTQ",
  status: "ready",
  size_gb: 1,
  ...extra,
  location: extra.location ?? `/cloud/${name}`,
});

const alignSchema: InputSchema = {
  properties: {
    r1: { type: "string", format: "path" },
    r2: { type: "string", format: "path" },
    outdir: { type: "string", format: "path" },
  },
};

const trioSchema: InputSchema = {
  properties: {
    proband: { type: "string", format: "path" },
    mother: { type: "string", format: "path" },
    father: { type: "string", format: "path" },
    outdir: { type: "string", format: "path" },
  },
};

test("#2223: onlineOnlyInputs detects online-only R2 mate when paired and ignores it when single-end", () => {
  const r1 = file("r1.fq.gz", { status: "ready" });
  const r2 = file("r2.fq.gz", { status: "online_only" });
  const library: Library = { people: [{ id: "p1", name: "Alice", files: [r1, r2] }], unassigned: [], unlisted: [] };

  const pairedValues = activeToolDrafts({
    drafts: { r1: r1.location, r2: r2.location, outdir: "/cloud/out" },
    inactive: [],
    hasMate: true,
    paired: true,
    multiSelected: [],
    familyOption: false,
    useLibraryPed: false,
    familyRecords: [],
    regionChooser: false,
    regionGene: false,
    hasPanelScope: false,
    regionMode: "whole",
  });
  assert.deepEqual(onlineOnlyInputs({ schema: alignSchema, values: pairedValues, library, multi: [] }), [
    { id: "r2.fq.gz", name: "r2.fq.gz" },
  ]);

  const singleValues = activeToolDrafts({
    drafts: { r1: r1.location, r2: r2.location, outdir: "/cloud/out" },
    inactive: [],
    hasMate: true,
    paired: false,
    multiSelected: [],
    familyOption: false,
    useLibraryPed: false,
    familyRecords: [],
    regionChooser: false,
    regionGene: false,
    hasPanelScope: false,
    regionMode: "whole",
  });
  assert.deepEqual(onlineOnlyInputs({ schema: alignSchema, values: singleValues, library, multi: [] }), []);
});

test("#2223: onlineOnlyInputs detects online-only mother/father in TrioSources with local proband", () => {
  const proband = file("child.vcf.gz", { tag: "VCF", status: "ready" });
  const mother = file("mother.vcf.gz", { tag: "VCF", status: "online_only" });
  const father = file("father.vcf.gz", { tag: "VCF", status: "online_only" });
  const library: Library = {
    people: [{ id: "fam", name: "Family", files: [proband, mother, father] }],
    unassigned: [],
    unlisted: [],
  };

  assert.deepEqual(
    onlineOnlyInputs({
      schema: trioSchema,
      values: { proband: proband.location, mother: mother.location, father: father.location },
      library,
      multi: [],
    }),
    [
      { id: "mother.vcf.gz", name: "mother.vcf.gz" },
      { id: "father.vcf.gz", name: "father.vcf.gz" },
    ]
  );
});

test("#2223: onlineOnlyInputs incorporates preflight input_online_only diagnostics and deduplicates library hits", () => {
  const mother = file("mother.vcf.gz", { tag: "VCF", status: "online_only" });
  const library: Library = {
    people: [{ id: "fam", name: "Family", files: [mother] }],
    unassigned: [],
    unlisted: [],
  };

  assert.deepEqual(
    onlineOnlyInputs({
      schema: trioSchema,
      values: { mother: mother.location },
      library,
      multi: [],
      diagnostics: [
        {
          code: "input_online_only",
          field: "mother",
          severity: "warning",
          message: "Make mother.vcf.gz available on this device first.",
          path: mother.location,
        },
        {
          code: "input_online_only",
          field: "input",
          severity: "warning",
          message: "Make local.bam.bai available on this device first.",
          path: "/external/local.bam.bai",
        },
      ],
    }),
    [
      { id: "mother.vcf.gz", name: "mother.vcf.gz" },
      { id: "path:/external/local.bam.bai", name: "local.bam.bai" },
    ]
  );
});

test("#2411: coveringOnlineOnlyConfirmation binds the confirmation to the estimate digest the person saw", () => {
  const bam = [{ id: "reads", name: "reads.bam" }];
  const first = { online_only_digest: "a".repeat(64), online_only_references: ["manifest.json"] };
  // A re-estimate swapped /one/manifest.json for /two/manifest.json: same names, new digest.
  const swapped = { online_only_digest: "b".repeat(64), online_only_references: ["manifest.json"] };
  const confirmed = onlineOnlyConfirmation(bam, first);
  assert.deepEqual(coveringOnlineOnlyConfirmation(bam, first, confirmed), confirmed);
  assert.equal(coveringOnlineOnlyConfirmation(bam, swapped, confirmed), undefined);

  // Confirmed before any estimate: the same files with no reference carry forward with the estimate's digest.
  const early = onlineOnlyConfirmation(bam);
  const filesOnly = { online_only_digest: "c".repeat(64), online_only_references: [] };
  assert.deepEqual(coveringOnlineOnlyConfirmation(bam, undefined, early), { files: "reads", digest: undefined });
  assert.deepEqual(coveringOnlineOnlyConfirmation(bam, filesOnly, early), {
    files: "reads",
    digest: filesOnly.online_only_digest,
  });
  // A reference, or a changed file set, asks again.
  assert.equal(coveringOnlineOnlyConfirmation(bam, first, early), undefined);
  const withIndex = [...bam, { id: "path:/cloud/reads.bam.bai", name: "reads.bam.bai" }];
  assert.equal(coveringOnlineOnlyConfirmation(withIndex, filesOnly, early), undefined);
  assert.equal(coveringOnlineOnlyConfirmation(withIndex, first, confirmed), undefined);
});
