import assert from "node:assert/strict";
import test from "node:test";
import {
  ariaSort,
  matchesKeywordQuery,
  nextTableSort,
  sortTableRows,
  type SortColumn,
} from "../src/components/table-sort.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import type { Inventory } from "../src/references/api.ts";
import { buildDataRows, filterDataRows, sortDataRows } from "../src/references/data-rows.ts";
import { buildGenomeRows, filterGenomeRows, sortGenomeRows } from "../src/references/genome-rows.ts";
import { sortPersonSummaries, summarizePerson } from "../src/routes/library/person-summary.ts";
import type { Tool } from "../src/settings/api.ts";
import { inventoryGroups, matchesToolFilter, sortedToolInstall, sortTools } from "../src/settings/tool-inventory.ts";

test("#2200: matchesKeywordQuery matches every whitespace-separated term case-insensitively", () => {
  assert.equal(matchesKeywordQuery(["Ada Lovelace", "GRCh38", undefined], ""), true);
  assert.equal(matchesKeywordQuery(["Ada Lovelace", "GRCh38", null], "   "), true);
  assert.equal(matchesKeywordQuery(["Ada Lovelace", "GRCh38", "CRAM"], "cram ada"), true);
  assert.equal(matchesKeywordQuery(["Ada Lovelace", "GRCh38", "CRAM"], "ada hg19"), false);
});

test("#2200: nextTableSort and ariaSort cycle ascending, descending and none cleanly", () => {
  const first = nextTableSort(null, "size");
  assert.deepEqual(first, { column: "size", direction: "ascending" });
  assert.equal(ariaSort(first, "size"), "ascending");
  assert.equal(ariaSort(first, "name"), "none");

  const reversed = nextTableSort(first, "size");
  assert.deepEqual(reversed, { column: "size", direction: "descending" });
  assert.equal(ariaSort(reversed, "size"), "descending");

  const switched = nextTableSort(reversed, "name");
  assert.deepEqual(switched, { column: "name", direction: "ascending" });
  assert.equal(ariaSort(null, "name"), "none");
});

test("#2200: sortTableRows sorts numerically, naturally, stably, and keeps empty values last", () => {
  type Row = { id: string; label: string; size?: number | null };
  const rows: Row[] = [
    { id: "c", label: "Tool v10", size: 1_000_000_000 },
    { id: "d", label: "Tool v2", size: undefined },
    { id: "a", label: "Tool v9", size: 500_000 },
    { id: "b", label: "tool v9", size: 3_100_000_000 },
    { id: "e", label: "   ", size: Number.NaN },
  ];
  const columns: readonly SortColumn<Row, "label" | "size">[] = [
    { id: "label", label: "Label", value: (row) => row.label },
    { id: "size", label: "Size", value: (row) => row.size, tieBreak: (row) => row.id },
  ];

  // Default order (null) preserves exact original order without mutating input.
  assert.deepEqual(
    sortTableRows(rows, columns, null).map((r) => r.id),
    ["c", "d", "a", "b", "e"]
  );

  // Numeric size ascending: 500 KB < 1 GB < 3.1 GB, then missing values (d, e) last in tie-break order.
  assert.deepEqual(
    sortTableRows(rows, columns, { column: "size", direction: "ascending" }).map((r) => r.id),
    ["a", "c", "b", "d", "e"]
  );

  // Numeric size descending: 3.1 GB > 1 GB > 500 KB, empty values STILL last.
  assert.deepEqual(
    sortTableRows(rows, columns, { column: "size", direction: "descending" }).map((r) => r.id),
    ["b", "c", "a", "d", "e"]
  );

  // Natural text collation ascending: v2 < v9 (a before b stably) < v10, blank label last.
  assert.deepEqual(
    sortTableRows(rows, columns, { column: "label", direction: "ascending" }, "en").map((r) => r.id),
    ["d", "a", "b", "c", "e"]
  );

  // Natural text collation descending: v10 > v9 (a before b stably) > v2, blank label STILL last.
  assert.deepEqual(
    sortTableRows(rows, columns, { column: "label", direction: "descending" }, "en").map((r) => r.id),
    ["c", "a", "b", "d", "e"]
  );
});

test("#2200: Library person summaries sort by name, numeric file count, numeric coverage, and reset to default", () => {
  const file = (overrides: Partial<GenomeFile> & { id: string; name: string; tag: string }): GenomeFile => ({
    size_gb: 1,
    status: "ready",
    ...overrides,
  });
  const people: Person[] = [
    {
      id: "zoe",
      name: "Zoe",
      files: [
        file({ id: "z1", name: "z.cram", tag: "CRAM", build: "hg38", depth: 9.5 }),
        file({ id: "z2", name: "z.vcf", tag: "VCF", compressed_copy_id: "z3" }),
        file({ id: "z3", name: "z.vcf.gz", tag: "VCF" }),
      ],
    },
    {
      id: "ada",
      name: "Ada",
      files: [file({ id: "a1", name: "a.bam", tag: "BAM", build: "hg19", depth: 32 })],
    },
    {
      id: "ben",
      name: "Ben",
      files: [],
    },
    {
      id: "claire",
      name: "Claire",
      files: [file({ id: "c1", name: "c.bam", tag: "BAM", build: "t2t", depth: 0 })],
    },
  ];
  const context = {
    jobs: new Map(),
    liveWork: new Map(),
    jobProgress: () => undefined,
    progress: {},
  };
  const summaries = people.map((person) => summarizePerson(person, context));

  assert.deepEqual(
    sortPersonSummaries(summaries, { column: "person", direction: "ascending" }, "en").map((r) => r.person.id),
    ["ada", "ben", "claire", "zoe"]
  );
  // Coverage numeric ascending: 0x (claire) < 9.5x (zoe) < 32x (ada), missing (ben) last.
  assert.deepEqual(
    sortPersonSummaries(summaries, { column: "coverage", direction: "ascending" }, "en").map((r) => r.person.id),
    ["claire", "zoe", "ada", "ben"]
  );
  // Coverage numeric descending: 32x (ada) > 9.5x (zoe) > 0x (claire), missing (ben) STILL last.
  assert.deepEqual(
    sortPersonSummaries(summaries, { column: "coverage", direction: "descending" }, "en").map((r) => r.person.id),
    ["ada", "zoe", "claire", "ben"]
  );
  // File count descending: zoe has 2 non-copy files (compressed copy collapsed), ada & claire have 1, ben has 0 (last).
  assert.deepEqual(
    sortPersonSummaries(summaries, { column: "files", direction: "descending" }, "en").map((r) => r.person.id),
    ["zoe", "ada", "claire", "ben"]
  );
  // Reset restores original server order.
  assert.deepEqual(
    sortPersonSummaries(summaries, null, "en").map((r) => r.person.id),
    ["zoe", "ada", "ben", "claire"]
  );
});

test("#2200: Reference genomes and data rows sort by numeric byte size, text columns, and multi-word filter", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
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
      annotations: {
        clinvar: { hg38: { installed: true }, hg19: { installed: false } },
      },
      managedResources: {
        hg38: { dbsnp: "installed", "gene-map": "missing", cytobands: "missing" },
        hg19: { dbsnp: "missing", "gene-map": "missing", cytobands: "missing" },
      },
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

  const genomes = buildGenomeRows(inventory, [], [], null);
  const defaultOrder = genomes.map((r) => r.code);
  // Numeric byte size ascending: 500 KB (custom.fa) < 1 GB (hs38d1) < 3.1 GB (hs38), unknown size (T2Tv20) last.
  assert.deepEqual(
    sortGenomeRows(genomes, { column: "size", direction: "ascending" }, "en").map((r) => r.code),
    ["custom.fa", "hs38d1", "hs38", "T2Tv20"]
  );
  // Numeric byte size descending: 3.1 GB > 1 GB > 500 KB, unknown size STILL last.
  assert.deepEqual(
    sortGenomeRows(genomes, { column: "size", direction: "descending" }, "en").map((r) => r.code),
    ["hs38", "hs38d1", "custom.fa", "T2Tv20"]
  );
  assert.deepEqual(
    sortGenomeRows(genomes, null, "en").map((r) => r.code),
    defaultOrder
  );
  assert.deepEqual(
    filterGenomeRows(genomes, "all", "grch38 hs38d1").map((r) => r.code),
    ["hs38d1"]
  );
  assert.deepEqual(
    filterGenomeRows(genomes, "installed", "grch38").map((r) => r.code),
    ["hs38"]
  );

  const dataRows = buildDataRows(inventory, []);
  const sortedByName = sortDataRows(dataRows, { column: "name", direction: "ascending" }, "en");
  assert.ok(sortedByName.length >= 4);
  for (let i = 1; i < sortedByName.length; i += 1) {
    const prev = sortedByName[i - 1];
    const curr = sortedByName[i];
    assert.ok(prev && curr);
    assert.ok(prev.name.localeCompare(curr.name, "en", { numeric: true, sensitivity: "base" }) <= 0);
  }
  assert.deepEqual(
    filterDataRows(dataRows, "all", "dbsnp grch38").map((r) => r.id),
    ["dbsnp-hg38"]
  );

  // #2194 + #2200: Reference data sorts numerically by diskBytes (when installed) or estimatedBytes, keeping unknown sizes last.
  const sizedInventory: Inventory = {
    ...inventory,
    status: {
      ...inventory.status,
      annotations: {
        clinvar: { hg38: { installed: true }, hg19: { installed: false } },
        custom_unknown: { hg38: { installed: false } },
      },
      resourceSizes: { clinvar: 1_000_000 },
    },
  };
  const sizedRows = buildDataRows(sizedInventory, []).filter((row) =>
    ["cytobands-hg38", "annotation-clinvar", "gene-map", "dbsnp-hg38", "vep", "annotation-custom_unknown"].includes(
      row.id
    )
  );
  assert.deepEqual(
    sortDataRows(sizedRows, { column: "size", direction: "ascending" }, "en").map((r) => r.id),
    ["cytobands-hg38", "annotation-clinvar", "gene-map", "dbsnp-hg38", "vep", "annotation-custom_unknown"]
  );
  assert.deepEqual(
    sortDataRows(sizedRows, { column: "size", direction: "descending" }, "en").map((r) => r.id),
    ["vep", "dbsnp-hg38", "gene-map", "annotation-clinvar", "cytobands-hg38", "annotation-custom_unknown"]
  );
});

test("#2200: Tools sort naturally by name, status and version and filter by multi-word keywords", () => {
  const tools: Tool[] = [
    { name: "samtools", group: "mandatory", status: "installed", version: "1.21" },
    { name: "bcftools", group: "mandatory", status: "installed", version: "1.9" },
    { name: "sniffles", group: "optional", status: "missing", environment: "longread" },
    { name: "plink2", group: "optional", status: "installed", version: "2.0.0", environment: "jartools" },
  ];

  assert.deepEqual(
    sortTools(tools, { column: "name", direction: "ascending" }, "en").map((t) => t.name),
    ["bcftools", "plink2", "samtools", "sniffles"]
  );
  // Natural numeric version sort: 1.9 < 1.21 < 2.0.0, missing version (sniffles) last.
  assert.deepEqual(
    sortTools(tools, { column: "version", direction: "ascending" }, "en").map((t) => t.name),
    ["bcftools", "samtools", "plink2", "sniffles"]
  );
  assert.deepEqual(
    sortTools(tools, { column: "version", direction: "descending" }, "en").map((t) => t.name),
    ["plink2", "samtools", "bcftools", "sniffles"]
  );
  assert.deepEqual(
    tools.filter((tool) => matchesToolFilter(tool, "all", "longread missing")).map((t) => t.name),
    ["sniffles"]
  );
  assert.deepEqual(
    sortTools(tools, null, "en").map((t) => t.name),
    ["samtools", "bcftools", "sniffles", "plink2"]
  );
});

test("#2200: sortedToolInstall preserves the requested tool install target in shared environments", () => {
  const samtools: Tool = { name: "samtools", group: "mandatory", status: "installed", version: "1.21" };
  const pbsv: Tool = { name: "pbsv", group: "optional", status: "missing", environment: "pacbio", canInstall: true };
  const sniffles: Tool = {
    name: "sniffles",
    group: "optional",
    status: "missing",
    environment: "pacbio",
    canInstall: true,
  };
  const [group] = inventoryGroups([samtools, pbsv, sniffles]);
  assert.ok(group);
  assert.equal(group.install, pbsv);

  assert.equal(sortedToolInstall(sniffles, group, "sniffles"), sniffles);
  assert.equal(sortedToolInstall(pbsv, group, "sniffles"), pbsv);
  assert.equal(sortedToolInstall(sniffles, group, undefined), pbsv);
  assert.equal(sortedToolInstall(samtools, undefined, "samtools"), undefined);

  const installedSniffles: Tool = { ...sniffles, status: "installed", canInstall: false };
  const [mixedGroup] = inventoryGroups([pbsv, installedSniffles]);
  assert.ok(mixedGroup);
  assert.equal(mixedGroup.install, pbsv);
  assert.equal(sortedToolInstall(installedSniffles, mixedGroup, "sniffles"), undefined);
  assert.equal(sortedToolInstall(pbsv, mixedGroup, "sniffles"), pbsv);
});
