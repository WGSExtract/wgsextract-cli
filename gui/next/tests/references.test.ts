import assert from "node:assert/strict";
import test from "node:test";
import type { Job } from "../src/jobs/api.ts";
import type { Inventory } from "../src/references/api.ts";
import { buildDataRows, filterDataRows } from "../src/references/data-rows.ts";
import { buildGenomeRows, filterGenomeRows } from "../src/references/genome-rows.ts";
import { referenceUsage } from "../src/references/model.ts";
import { referenceSection } from "../src/references/routes.ts";

test("#2180: referenceSection resolves only canonical reference routes", () => {
  assert.equal(referenceSection("references/genomes"), "genomes");
  assert.equal(referenceSection("references/genomes?genome=hs38"), "genomes");
  assert.equal(referenceSection("references/data"), "data");
  assert.equal(referenceSection("references/examples"), "examples");
  assert.equal(referenceSection("references"), null);
  assert.equal(referenceSection("tools/programs"), null);
});

test("#2180: buildGenomeRows merges installed, catalog, needed and downloading genomes into one table", () => {
  const library = "/fixtures/ref";
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: library, exists: true },
      referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
      genomes: [
        {
          name: "hs38.fa.gz",
          sizeBytes: 3_100_000_000,
          configured: true,
          faiIndex: true,
          gziIndex: true,
          bwaIndex: false,
          bwaMem2Index: false,
          bwaMem3Index: false,
        },
        {
          name: "custom.fa",
          sizeBytes: 500_000,
          faiIndex: false,
          bwaIndex: false,
          bwaMem2Index: false,
          bwaMem3Index: false,
        },
      ],
      annotations: {},
      vepCache: { versions: [] },
    },
    listing: {
      genomes: [
        { code: "hs38", file: "hs38.fa.gz", build: "hg38", status: "installed", size_bytes: 3_100_000_000 },
        { code: "hs38d1", file: "hs38d1.fa.gz", build: "hg38", status: "missing", size_bytes: 0, remote_bytes: 1e9 },
        { code: "T2Tv20", file: "chm13v2.0.fa.gz", build: "t2t", status: "missing", size_bytes: 0 },
      ],
    },
    removalAllowed: false,
    downloadsAvailable: true,
  };
  const local = new Map(inventory.status.genomes.map((row) => [row.name, row]));
  const needed = referenceUsage(
    [
      {
        id: "alex",
        name: "Alex",
        files: [
          {
            id: "f1",
            name: "alex.bam",
            tag: "BAM",
            build: "hg38",
            ref: "hs38d1",
            size_gb: 1,
            status: "ready",
          },
        ],
      },
    ],
    [],
    inventory.listing.genomes,
    local
  );
  const jobs: Job[] = [
    {
      id: "dl-t2t",
      op: "ref/library",
      lane: "download",
      status: "running",
      created: "2026-01-01",
      reference_download: { code: "T2Tv20", library },
    },
  ];

  const rows = buildGenomeRows(inventory, needed, jobs, "hs38d1");
  assert.deepEqual(
    rows.map((row) => [row.code, row.state, row.requested]),
    [
      ["hs38d1", "missing", true],
      ["T2Tv20", "downloading", false],
      ["hs38", "installed", false],
      ["custom.fa", "unindexed", false],
    ]
  );
  assert.equal(filterGenomeRows(rows, "needed", "").length, 1);
  assert.equal(filterGenomeRows(rows, "installed", "").length, 3);
  assert.equal(filterGenomeRows(rows, "not-installed", "").length, 1);
  assert.equal(filterGenomeRows(rows, "all", "alex").length, 1);
});

test("#2180: buildDataRows builds unified reference data rows with viewer tags and active downloads", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: { clinvar: { hg38: { installed: true }, hg19: { installed: false } } },
      managedResources: {
        hg38: { dbsnp: "installed", "gene-map": "missing", cytobands: "missing" },
        hg19: { dbsnp: "unindexed", "gene-map": "missing", cytobands: "missing" },
      },
      bootstrap: { installedVersion: "1.0", availableVersion: "2.0", updateAvailable: true },
      ancestry: { installed: false, file: "/fixtures/ref/ancestry.npz" },
      vepCache: { versions: ["116_GRCh38"], states: { "116_GRCh38": "installed" }, path: "/fixtures/vep" },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    resourceRemovalAllowed: true,
    downloadsAvailable: true,
  };
  const jobs: Job[] = [
    {
      id: "dl-gm",
      op: "ref/gene-map",
      lane: "download",
      status: "running",
      created: "2026-01-01",
    },
  ];
  const rows = buildDataRows(inventory, jobs);
  const geneMap = rows.find((row) => row.id === "gene-map");
  assert.equal(geneMap?.state, "downloading");
  assert.equal(geneMap?.activeJob?.id, "dl-gm");
  assert.equal(rows.find((row) => row.id === "bootstrap")?.state, "update");
  assert.equal(rows.find((row) => row.id === "dbsnp-hg38")?.state, "installed");
  assert.equal(rows.find((row) => row.id === "dbsnp-hg19")?.state, "unindexed");
  assert.equal(rows.find((row) => row.id === "ancestry")?.state, "missing");
  assert.equal(rows.find((row) => row.id === "vep")?.state, "installed");
  assert.ok(filterDataRows(rows, "viewer", "").every((row) => row.viewer));
  assert.equal(filterDataRows(rows, "all", "clinvar").length, 1);
});

test("#2180: buildDataRows leaves build-specific transfers in fallback and derives VEP state from cache states", () => {
  const base = (vepCache: Inventory["status"]["vepCache"]): Inventory => ({
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: {},
      managedResources: {
        hg38: { dbsnp: "installed", cytobands: "missing" },
        hg19: { dbsnp: "missing", cytobands: "installed" },
      },
      vepCache,
    },
    listing: { genomes: [] },
    removalAllowed: false,
    downloadsAvailable: true,
  });
  const jobs: Job[] = [
    { id: "dl-dbsnp", op: "ref/dbsnp", lane: "download", status: "running", created: "2026-01-01" },
    { id: "dl-cyto", op: "ref/cytobands", lane: "download", status: "running", created: "2026-01-01" },
  ];

  const unindexedRows = buildDataRows(
    base({ versions: ["116_GRCh38"], states: { "116_GRCh38": "unindexed" }, path: "/fixtures/vep" }),
    jobs
  );
  assert.equal(unindexedRows.find((row) => row.id === "dbsnp-hg38")?.activeJob, undefined);
  assert.equal(unindexedRows.find((row) => row.id === "dbsnp-hg19")?.activeJob, undefined);
  assert.equal(unindexedRows.find((row) => row.id === "dbsnp-hg38")?.state, "installed");
  assert.equal(unindexedRows.find((row) => row.id === "dbsnp-hg19")?.state, "missing");
  assert.equal(unindexedRows.find((row) => row.id === "cytobands-hg38")?.activeJob, undefined);
  assert.equal(unindexedRows.find((row) => row.id === "cytobands-hg19")?.activeJob, undefined);
  assert.equal(unindexedRows.find((row) => row.id === "vep")?.state, "unindexed");

  const mixedVep = buildDataRows(
    base({
      versions: ["116_GRCh38", "115_GRCh37"],
      states: { "116_GRCh38": "installed", "115_GRCh37": "unindexed" },
    }),
    []
  );
  assert.equal(mixedVep.find((row) => row.id === "vep")?.state, "unindexed");

  const emptyStatesVep = buildDataRows(base({ versions: ["116_GRCh38"], states: {} }), []);
  assert.equal(emptyStatesVep.find((row) => row.id === "vep")?.state, "missing");

  const fallbackVep = buildDataRows(base({ versions: ["116_GRCh38"] }), []);
  assert.equal(fallbackVep.find((row) => row.id === "vep")?.state, "installed");
});
