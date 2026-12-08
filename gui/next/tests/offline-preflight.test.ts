import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile, Library } from "../src/library.ts";
import { activeToolDrafts } from "../src/tools/form-validation.ts";
import { onlineOnlyInputs } from "../src/tools/offline-preflight.ts";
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
