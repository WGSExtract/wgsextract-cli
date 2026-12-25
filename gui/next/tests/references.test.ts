import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { isUseAllowed, resourceLicenseSummary, usePolicyDecision } from "../../app/shared/policy.ts";
import type { Job } from "../src/jobs/api.ts";
import { activeLocale, setLocale, type Locale } from "../src/locale.ts";
import {
  cachedReferences,
  clearReferencesCache,
  downloadReference,
  readReferences,
  type DownloadSelection,
  type Inventory,
} from "../src/references/api.ts";
import { datasetMetadata, datasetPolicyLicenseId } from "../src/references/data-metadata.ts";
import {
  buildDataRows,
  compareBuildKey,
  dataRowLicense,
  dataStateLabel,
  filterDataRows,
  isInstalledData,
} from "../src/references/data-rows.ts";
import { buildGenomeRows, filterGenomeRows } from "../src/references/genome-rows.ts";
import { referenceIndexes, referenceUsage, unmatchedReferences } from "../src/references/model.ts";
import { referenceSection } from "../src/references/routes.ts";
import { expectFulfilled, exploreSchedules, installDesktopGlobals } from "./schedule.ts";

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
      op: "ref/get",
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

test("#2733: buildGenomeRows marks ftp:// catalog references as supported while keeping sftp/file/rsync unsupported", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
      genomes: [],
      annotations: {},
      vepCache: { versions: [] },
    },
    listing: {
      genomes: [
        {
          code: "THG1243v3",
          file: "hg01243_v3.fna.gz",
          url: "ftp://ftp.ccb.jhu.edu/pub/data/Homo_sapiens/PR1/v3.0/Assembly/PR1.fa.gz",
          build: "t2t",
          status: "missing",
          size_bytes: 0,
          remote_bytes: 894_597_914,
        },
        {
          code: "sftp-ref",
          file: "sftp.fa.gz",
          url: "sftp://public.example/sftp.fa.gz",
          build: "hg38",
          status: "missing",
          size_bytes: 0,
        },
        {
          code: "file-ref",
          file: "local.fa.gz",
          url: "file:///tmp/local.fa.gz",
          build: "hg38",
          status: "missing",
          size_bytes: 0,
        },
        {
          code: "rsync-ref",
          file: "rsync.fa.gz",
          url: "rsync://public.example/rsync.fa.gz",
          build: "hg38",
          status: "missing",
          size_bytes: 0,
        },
      ],
    },
    removalAllowed: false,
    downloadsAvailable: true,
  };

  const rows = buildGenomeRows(inventory, [], [], null);
  const byCode = new Map(rows.map((row) => [row.code, row]));
  assert.equal(byCode.get("THG1243v3")?.supportedDownload, true);
  assert.equal(byCode.get("THG1243v3")?.downloadBytes, 894_597_914);
  assert.equal(byCode.get("sftp-ref")?.supportedDownload, false);
  assert.equal(byCode.get("file-ref")?.supportedDownload, false);
  assert.equal(byCode.get("rsync-ref")?.supportedDownload, false);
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
      ancestry: { installed: false, file: "/fixtures/library/ancestry.npz" },
      vepCache: { versions: ["116_GRCh38"], states: { "116_GRCh38": "installed" }, path: "/fixtures/vep" },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    resourceRemovalAllowed: true,
    downloadsAvailable: true,
  };
  const jobs: Job[] = [
    {
      id: "dl-yb",
      op: "data/get",
      recipe_selector: "ybrowse",
      lane: "download",
      status: "running",
      created: "2026-01-01",
    },
  ];
  const rows = buildDataRows(inventory, jobs);
  const ybrowse = rows.find((row) => row.id === "ybrowse");
  assert.equal(ybrowse?.state, "downloading");
  assert.equal(ybrowse?.activeJob?.id, "dl-yb");
  assert.equal(rows.find((row) => row.id === "bootstrap")?.state, "update");
  const dbsnp = rows.find((row) => row.id === "dbsnp");
  assert.equal(dbsnp?.kind, "annotation");
  assert.equal(dbsnp.builds.find((b) => b.buildKey === "hg38")?.state, "installed");
  assert.equal(dbsnp.builds.find((b) => b.buildKey === "hg19")?.state, "unindexed");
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
    {
      id: "dl-dbsnp",
      op: "data/get",
      recipe_selector: "dbsnp",
      lane: "download",
      status: "running",
      created: "2026-01-01",
    },
    {
      id: "dl-cyto",
      op: "data/get",
      recipe_selector: "cytobands",
      lane: "download",
      status: "running",
      created: "2026-01-01",
    },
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

test("#2194: buildDataRows attaches metadata, sizes, versions and action modes to all annotation databases, ancestry and bootstrap", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: {
        clinvar: {
          hg38: { installed: true, file: "/fixtures/ref/downloads/clinvar_hg38.vcf.gz" },
          hg19: { installed: false },
        },
        revel: { hg38: { installed: false }, hg19: { installed: false } },
        gnomad: {
          hg38: { installed: true, file: "/fixtures/ref/downloads/gnomad_hg38.tsv.gz" },
          hg19: { installed: false },
        },
        cadd: {
          hg38: { installed: false },
          hg19: { installed: true, file: "/fixtures/ref/downloads/cadd_hg19.tsv.gz" },
        },
        gerp: { hg38: { installed: false }, hg19: { installed: false } },
        phylop: { hg38: { installed: false }, hg19: { installed: false } },
        spliceai: { hg38: { installed: false }, hg19: { installed: false } },
        alphamissense: { hg38: { installed: false }, hg19: { installed: false } },
        pharmgkb: { hg38: { installed: true, file: "/fixtures/ref/downloads/pharmgkb_hg38.tsv.gz" } },
      },
      gnomadReleases: {
        "2.1.1": { hg38: { installed: false }, hg19: { installed: false } },
        "4.1": { hg38: { installed: true, file: "/fixtures/ref/downloads/gnomad_hg38.tsv.gz" } },
      },
      resourceSizes: {
        clinvar: 205_000_000,
        gnomad: 4_500_000_000,
        cadd: 86_000_000_000,
        ancestry: 16_200_000,
      },
      bootstrap: {
        installed: true,
        installedVersion: "0.3.0",
        availableVersion: "0.4.0",
        updateAvailable: true,
        downloadBytes: 193_219_540,
      },
      ancestry: { installed: true, file: "/fixtures/library/ancestry/wgsextract-ancestry-hgdp1kg-v1.npz" },
      vepCache: { versions: [] },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    resourceRemovalAllowed: true,
    downloadsAvailable: true,
  };
  const jobs: Job[] = [
    {
      id: "dl-revel",
      op: "data/get",
      recipe_selector: "revel",
      lane: "download",
      status: "running",
      created: "2026-01-01",
    },
  ];
  const rows = buildDataRows(inventory, jobs);

  const bootstrap = rows.find((row) => row.id === "bootstrap");
  assert.equal(bootstrap?.state, "update");
  assert.match(bootstrap?.version ?? "", /v0\.3\.0.*v0\.4\.0/);
  assert.ok(bootstrap?.purpose && bootstrap.license && bootstrap.source);

  // Mixed release/build install states split into dedicated rows per release/build.
  const gnomadV4 = rows.find((row) => row.id === "annotation-gnomad-4.1");
  assert.equal(gnomadV4?.kind, "managed");
  assert.equal(gnomadV4.releaseKey, "4.1");
  assert.match(gnomadV4.version, /v4\.1/);
  assert.equal(gnomadV4.diskBytes, 4_500_000_000);

  const cadd38 = rows.find((row) => row.id === "annotation-cadd-hg38");
  assert.equal(cadd38?.kind, "managed");
  assert.equal(cadd38.buildKey, "hg38");

  const revel = rows.find((row) => row.id === "annotation-revel");
  assert.equal(revel?.state, "downloading");
  assert.equal(revel?.activeJob?.id, "dl-revel");

  const pharmgkb = rows.find((row) => row.id === "annotation-pharmgkb");
  assert.equal(pharmgkb?.kind, "annotation");
  assert.equal(pharmgkb.mode, "single");

  const ancestry = rows.find((row) => row.id === "ancestry");
  assert.equal(ancestry?.diskBytes, 16_200_000);
  assert.ok(ancestry?.license.includes("CC0"));

  // Every annotation row exposes purpose, source, license, version and estimated size.
  for (const key of ["clinvar", "revel", "gerp", "phylop", "spliceai", "alphamissense", "pharmgkb"]) {
    const row = rows.find((item) => item.id === `annotation-${key}`);
    assert.ok(row && row.kind === "annotation", key);
    assert.equal(row.resourceId, key);
    assert.ok(row.purpose && row.source && row.license && row.version && row.estimatedSize, key);
  }

  // Search matches source and license metadata too.
  assert.ok(filterDataRows(rows, "all", "DeepMind").some((row) => row.id === "annotation-alphamissense"));
  assert.ok(filterDataRows(rows, "all", "Illumina").some((row) => row.id === "annotation-spliceai"));
});

test("#2247: buildDataRows reports gnomAD state for each release and build", () => {
  const vcf = "/fixtures/ref/downloads/gnomad_hg38.vcf.bgz";
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: { gnomad: { hg38: { installed: true, file: vcf }, hg19: { installed: false, file: "" } } },
      gnomadReleases: {
        "2.1.1": { hg38: { installed: true, file: vcf }, hg19: { installed: false, file: "" } },
        "4.1": { hg38: { installed: false, file: "" } },
      },
      vepCache: { versions: [] },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    downloadsAvailable: true,
  };
  const gnomadRows = buildDataRows(inventory, []);
  const gnomadV2 = gnomadRows.find((row) => row.id === "annotation-gnomad-2.1.1");
  const gnomadV4 = gnomadRows.find((row) => row.id === "annotation-gnomad-4.1");
  assert.equal(gnomadV2?.kind, "managed");
  assert.equal(gnomadV4?.kind, "managed");
  assert.deepEqual(
    gnomadV2.builds.map((item) => [item.buildKey, item.state]),
    [
      ["hg19", "missing"],
      ["hg38", "installed"],
    ]
  );
  assert.deepEqual(
    gnomadV4.builds.map((item) => [item.buildKey, item.state]),
    [["hg38", "missing"]]
  );
});

test("#2683: bootstrap installed without installedVersion is reported as installed and uninstalled genomes ignore sidecar bytes", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
      genomes: [],
      annotations: {},
      bootstrap: {
        installed: true,
        availableVersion: "2",
        updateAvailable: false,
      },
      vepCache: { versions: [] },
    },
    listing: {
      genomes: [
        {
          code: "hg38",
          file: "hg38.fa.gz",
          build: "hg38",
          status: "missing",
          size_bytes: 42_180,
          remote_bytes: 983_000_000,
        },
        {
          code: "hg19",
          file: "hg19.fa.gz",
          build: "hg19",
          status: "missing",
          size_bytes: 42_180,
          remote_bytes: null,
        },
        {
          code: "GRCh37-",
          file: "partial.fa.gz",
          build: "hg19",
          status: "incomplete",
          size_bytes: 300_000_000,
        },
      ],
    },
    removalAllowed: false,
    downloadsAvailable: true,
  };

  const dataRows = buildDataRows(inventory, []);
  const bootstrap = dataRows.find((row) => row.id === "bootstrap");
  assert.equal(bootstrap?.kind, "bootstrap");
  assert.equal(bootstrap?.state, "installed");
  assert.notEqual(bootstrap?.detail, "Not installed");

  const genomeRows = buildGenomeRows(inventory, [], [], null);
  const hg38 = genomeRows.find((row) => row.code === "hg38");
  assert.equal(hg38?.state, "missing");
  assert.equal(hg38?.diskBytes, undefined);
  assert.equal(hg38?.downloadBytes, 983_000_000);

  const hg19 = genomeRows.find((row) => row.code === "hg19");
  assert.equal(hg19?.state, "missing");
  assert.equal(hg19?.diskBytes, undefined);
  assert.equal(hg19?.downloadBytes, null);

  const partial = genomeRows.find((row) => row.code === "GRCh37-");
  assert.equal(partial?.state, "incomplete");
  assert.equal(partial?.diskBytes, 300_000_000);
});

test("#2679: datasetMetadata drives all GUI reference licence summaries from central policy across all 4 locales", () => {
  const originalLocale = activeLocale();
  const datasetIds = [
    "bootstrap",
    "gene-map",
    "dbsnp",
    "cytobands",
    "microarray-targets",
    "aadr",
    "ancestry",
    "ybrowse",
    "vep",
    "clinvar",
    "revel",
    "gnomad",
    "cadd",
    "gerp",
    "phylop",
    "spliceai",
    "alphamissense",
    "pharmgkb",
  ] as const;
  const locales: readonly Locale[] = ["en", "de", "fr", "pt-BR"];
  try {
    for (const locale of locales) {
      setLocale(locale);
      for (const id of datasetIds) {
        const meta = datasetMetadata(id);
        assert.equal(meta.license, resourceLicenseSummary(id, { locale }), `${id} (${locale})`);
        assert.ok(meta.license.length > 0, `${id} (${locale}) has empty license`);
      }
    }

    // Owner-approved #5: ancestry states derived-component caveat instead of "free for any use",
    // and no parallel next.references.meta.*.license entries remain in BuiltinStrings.
    setLocale("en");
    const ancestry = datasetMetadata("ancestry");
    assert.match(ancestry.license, /terms for all derived components unspecified/i);
    assert.doesNotMatch(ancestry.license, /free for any use/i);
    for (const locale of locales) {
      const tomlPath = new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url);
      const source = readFileSync(tomlPath, "utf8");
      const stale = source.match(/^"next\.references\.meta\.[^"]+\.license"\s*=/gm) ?? [];
      assert.deepEqual(stale, [], `strings.${locale}.toml still carries parallel licence keys: ${stale.join(", ")}`);
    }
  } finally {
    setLocale(originalLocale);
  }
});

test("#2615: desktop datasetPolicyLicenseId resolves gnomAD v4.1 vs v2.1.1 without granting commercial on aggregate or v2", () => {
  assert.equal(datasetPolicyLicenseId("gnomad"), "gnomad");
  assert.equal(datasetPolicyLicenseId("gnomad", { release: "4.1" }), "gnomad_v4");
  assert.equal(datasetPolicyLicenseId("gnomad", { release: "2.1.1" }), "gnomad_v2");

  // Aggregate gnomad and v2.1.1 stay unverified; only v4.1 has a verified commercial grant.
  assert.equal(isUseAllowed("gnomad", "commercial"), false);
  assert.equal(usePolicyDecision("gnomad", "commercial"), "unverified");
  assert.equal(isUseAllowed(datasetPolicyLicenseId("gnomad", { release: "2.1.1" }), "commercial"), false);
  assert.equal(usePolicyDecision(datasetPolicyLicenseId("gnomad", { release: "2.1.1" }), "commercial"), "unverified");
  assert.equal(isUseAllowed(datasetPolicyLicenseId("gnomad", { release: "4.1" }), "commercial"), true);
  assert.equal(usePolicyDecision(datasetPolicyLicenseId("gnomad", { release: "4.1" }), "commercial"), "allowed");

  const originalLocale = activeLocale();
  try {
    setLocale("en");
    assert.equal(
      datasetMetadata("gnomad", { release: "4.1" }).license,
      resourceLicenseSummary("gnomad_v4", { locale: "en" })
    );
    assert.equal(
      datasetMetadata("gnomad", { release: "2.1.1" }).license,
      resourceLicenseSummary("gnomad_v2", { locale: "en" })
    );
    assert.equal(datasetPolicyLicenseId("gerp", { build: "hg38" }), "gerp_hg38");
    assert.equal(datasetPolicyLicenseId("gerp", { build: "hg19" }), "gerp_hg19");
    assert.equal(isUseAllowed(datasetPolicyLicenseId("gerp", { build: "hg38" }), "commercial"), true);
    assert.equal(isUseAllowed(datasetPolicyLicenseId("gerp", { build: "hg19" }), "commercial"), false);

    // Switching gnomAD release updates the displayed licence summary cleanly.
    const inv: Inventory = {
      status: {
        referenceLibrary: { path: "/fixtures/ref", exists: true },
        referenceGenomeLibrary: { available: true },
        genomes: [],
        annotations: { gnomad: { hg38: { installed: false }, hg19: { installed: false } } },
        gnomadReleases: {
          "2.1.1": { hg38: { installed: false }, hg19: { installed: false } },
          "4.1": { hg38: { installed: false }, hg19: { installed: false } },
        },
        vepCache: { versions: [] },
      },
      listing: { genomes: [] },
      removalAllowed: false,
      downloadsAvailable: true,
    };
    const [gnomadRow] = buildDataRows(inv, []).filter((row) => row.id === "annotation-gnomad");
    assert.ok(gnomadRow, "expected annotation-gnomad row");
    assert.equal(gnomadRow.license, resourceLicenseSummary("gnomad_v2", { locale: "en" }));
    assert.equal(dataRowLicense(gnomadRow, "2.1.1"), resourceLicenseSummary("gnomad_v2", { locale: "en" }));
    assert.equal(dataRowLicense(gnomadRow, "4.1"), resourceLicenseSummary("gnomad_v4", { locale: "en" }));
    assert.notEqual(dataRowLicense(gnomadRow, "4.1"), dataRowLicense(gnomadRow, "2.1.1"));

    // When v4.1 is installed, the initial row licence reflects gnomad_v4 until switched.
    const invV4: Inventory = {
      ...inv,
      status: {
        ...inv.status,
        gnomadReleases: {
          "2.1.1": { hg38: { installed: false }, hg19: { installed: false } },
          "4.1": { hg38: { installed: true }, hg19: { installed: false } },
        },
      },
    };
    const [gnomadV4Row] = buildDataRows(invV4, []).filter((row) => row.id === "annotation-gnomad-4.1");
    const [gnomadV2Row] = buildDataRows(invV4, []).filter((row) => row.id === "annotation-gnomad-2.1.1");
    assert.ok(gnomadV4Row && gnomadV2Row);
    assert.equal(gnomadV4Row.license, resourceLicenseSummary("gnomad_v4", { locale: "en" }));
    assert.equal(gnomadV2Row.license, resourceLicenseSummary("gnomad_v2", { locale: "en" }));
  } finally {
    setLocale(originalLocale);
  }
});

test("#2224: racing readReferences snapshots, clearReferencesCache, and token switches never cache stale or cross-token inventory", async (t) => {
  let fetchImpl: typeof globalThis.fetch = () => Promise.resolve(new Response(null, { status: 404 }));
  const globals = installDesktopGlobals(t, () => fetchImpl, "tok-1");
  t.after(() => clearReferencesCache());

  const makeInventory = (installed: boolean): Inventory => ({
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: { clinvar: { hg38: { installed } } },
      vepCache: { versions: [] },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    downloadsAvailable: true,
  });

  // Scenario 1: slower read1 (stale missing) racing with newer forced read2 (installed) and clearReferencesCache().
  const schedules = await exploreSchedules(({ hold }) => {
    globals.setToken("tok-1");
    clearReferencesCache();
    const controller = new AbortController();

    fetchImpl = async (_input, init) => {
      const parsed = JSON.parse(typeof init?.body === "string" ? init.body : "{}") as { force?: boolean };
      if (parsed.force) {
        await hold("fresh:reply");
        return Response.json(makeInventory(true));
      }
      await hold("stale:reply");
      return Response.json(makeInventory(false));
    };

    const stalePromise = readReferences(controller.signal);
    return {
      operations: {
        freshRead: () => readReferences(controller.signal, { force: true }),
        clear: () => {
          clearReferencesCache();
        },
      },
      async check(outcomes, trace) {
        await stalePromise;
        expectFulfilled(outcomes.freshRead);
        const cached = cachedReferences();
        const clearIndex = trace.indexOf("clear:start");
        const freshStartIndex = trace.indexOf("freshRead:start");
        if (clearIndex > freshStartIndex) {
          assert.equal(cached, undefined, "reads started before clearReferencesCache must never repopulate the cache");
        } else {
          assert.equal(
            cached?.status.annotations.clinvar?.hg38?.installed,
            true,
            "stale read finishing after newer forced read must never overwrite fresh inventory"
          );
        }
      },
    };
  });
  assert.ok(schedules > 1);

  // Scenario 2: a newer read B that fails (503) or aborts must not block an earlier valid read A from caching.
  for (const failureMode of ["http-503", "abort"] as const) {
    const failedNewerSchedules = await exploreSchedules(({ hold }) => {
      globals.setToken("tok-1");
      clearReferencesCache();
      const cA = new AbortController();
      const cB = new AbortController();

      fetchImpl = async (_input, init) => {
        const parsed = JSON.parse(typeof init?.body === "string" ? init.body : "{}") as { force?: boolean };
        if (parsed.force) {
          await hold("b:reply");
          if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
          return new Response(JSON.stringify({ error: "busy" }), {
            status: 503,
            headers: { "content-type": "application/json" },
          });
        }
        await hold("a:reply");
        return Response.json(makeInventory(true));
      };

      const readA = readReferences(cA.signal);
      const readB = readReferences(cB.signal, { force: true });
      const both = Promise.allSettled([readA, readB]);
      const operations: Record<string, () => unknown> =
        failureMode === "abort"
          ? {
              abortB: () => {
                cB.abort();
              },
            }
          : {};
      return {
        operations,
        async check() {
          const [outcomeA, outcomeB] = await both;
          assert.equal(outcomeA.status, "fulfilled");
          assert.equal(outcomeB.status, "rejected");
          assert.equal(
            cachedReferences()?.status.annotations.clinvar?.hg38?.installed,
            true,
            `failed/aborted newer read (${failureMode}) must not block valid in-flight read A from caching`
          );
        },
      };
    });
    assert.ok(failedNewerSchedules > 1);
  }

  // Scenario 3: session token switches while readReferences is in flight -> never tag tok-1 data under tok-2.
  const tokenSchedules = await exploreSchedules(({ hold }) => {
    globals.setToken("tok-1");
    clearReferencesCache();
    const controller = new AbortController();

    fetchImpl = async () => {
      await hold("read:reply");
      return Response.json(makeInventory(false));
    };

    const read = readReferences(controller.signal);
    return {
      operations: {
        switchToken: () => {
          globals.setToken("tok-2");
        },
      },
      async check() {
        await read;
        assert.equal(cachedReferences(), undefined, "in-flight read from tok-1 must never be cached under tok-2");
      },
    };
  });
  assert.ok(tokenSchedules > 1);
});

test("#2739: buildDataRows orders multi-build pills canonically (GRCh37, GRCh38, CHM13v2.0 / T2T)", () => {
  assert.deepEqual(["t2t", "hg38", "hg19"].sort(compareBuildKey), ["hg19", "hg38", "t2t"]);
  assert.deepEqual(["CHM13v2.0", "GRCh38", "GRCh37"].sort(compareBuildKey), ["GRCh37", "GRCh38", "CHM13v2.0"]);

  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: {
        clinvar: { hg38: { installed: true }, hg19: { installed: false } },
        custom: { t2t: { installed: false }, hg38: { installed: true }, hg19: { installed: true } },
      },
      managedResources: {
        hg38: { "gene-map": "installed", "microarray-targets": "missing", ybrowse: "missing" },
        hg19: { "gene-map": "missing", "microarray-targets": "missing", ybrowse: "missing" },
      },
      vepCache: { versions: [] },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    downloadsAvailable: true,
  };

  const rows = buildDataRows(inventory, []);
  const byId = (id: string) => rows.find((row) => row.id === id);

  const dbsnp = byId("dbsnp");
  assert.equal(dbsnp?.kind, "annotation");
  if (dbsnp?.kind === "annotation") {
    assert.equal(dbsnp.mode, "build-select");
    assert.equal(dbsnp.build, "Build 37 / Build 38");
  }
  assert.equal(byId("dbsnp-t2t"), undefined, "older CLIs report no T2T dbSNP");
  const managedResources = { ...inventory.status.managedResources, t2t: { dbsnp: "update" as const } };
  const t2t = buildDataRows({ ...inventory, status: { ...inventory.status, managedResources } }, []).find(
    (row) => row.id === "dbsnp-t2t"
  );
  assert.equal(t2t?.state, "update");
  assert.ok(t2t && isInstalledData(t2t));
  assert.equal(t2t && dataStateLabel(t2t), "Update available");
  const versionOf = (dbsnpReleases: Record<string, string>) =>
    buildDataRows({ ...inventory, status: { ...inventory.status, managedResources, dbsnpReleases } }, []).find(
      (row) => row.id === "dbsnp-t2t"
    )?.version;
  assert.equal(versionOf({ t2t: "151" }), "151 installed · 157 available");
  assert.equal(versionOf({ t2t: "157" }), "157");
  assert.equal(versionOf({}), "157");
  assert.equal(byId("gene-map"), undefined);
  assert.equal(byId("microarray-targets")?.build, "Build 37 / Build 38");
  assert.equal(byId("ybrowse")?.build, "Build 37 / Build 38");
  assert.equal(byId("vep")?.build, "Build 37 / Build 38");
  assert.equal(byId("annotation-clinvar")?.build, "Build 37 / Build 38");
  assert.equal(byId("annotation-custom")?.build, "Build 37 / Build 38 / T2T");
});

test("#2739: buildGenomeRows separates curated summaries from raw catalog descriptions while keeping both searchable", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
      genomes: [],
      annotations: {},
      vepCache: { versions: [] },
    },
    listing: {
      genomes: [
        {
          code: "GRCh37-",
          file: "GRCh37.primary_assembly.genome.fa.gz",
          build: "hg19",
          tag: "EBI37h",
          source: "GitHub",
          description: "GRCh37- (EBI Gencode Base Build 37 Model; @EU EBI) (primary)",
          status: "missing",
          size_bytes: 0,
        },
        {
          code: "hs38d1a",
          file: "hs38d1a.fna.gz",
          build: "hg38",
          tag: "1K38h",
          source: "GitHub",
          description: "hs38d1a Full Anal + 2385 hs38d1 Decoys (1K; @GitHub)",
          status: "missing",
          size_bytes: 0,
        },
      ],
    },
    removalAllowed: false,
    downloadsAvailable: true,
  };

  const rows = buildGenomeRows(inventory, [], [], null);
  const grch37 = rows.find((row) => row.code === "GRCh37-");
  const hs38d1a = rows.find((row) => row.code === "hs38d1a");
  assert.equal(grch37?.build, "Build 37");
  assert.equal(grch37?.name, "GRCh37 primary assembly");
  assert.equal(grch37?.summary, "GENCODE GRCh37 primary assembly.");
  assert.equal(grch37?.catalogDescription, "GRCh37- (EBI Gencode Base Build 37 Model; @EU EBI) (primary)");
  assert.equal(hs38d1a?.summary, "");
  assert.equal(hs38d1a?.catalogDescription, "hs38d1a Full Anal + 2385 hs38d1 Decoys (1K; @GitHub)");
  assert.equal(filterGenomeRows(rows, "all", "EBI Gencode").length, 1);
  assert.equal(filterGenomeRows(rows, "all", "Decoys").length, 1);
});

test("#2739: referenceUsage and unmatchedReferences keep build-only CRAM aliases unmatched, avoid fabricating exact usage on non-CRAM build aliases, and split unmatched rows per file", () => {
  const catalog: Inventory["listing"]["genomes"] = [
    { code: "hs38", file: "hs38.fa.gz", build: "hg38", status: "installed", size_bytes: 3_100_000_000 },
    {
      code: "GRCh38",
      file: "Homo_sapiens.GRCh38.dna.toplevel.fa.gz",
      build: "hg38",
      status: "missing",
      size_bytes: 0,
    },
    { code: "hs37d5", file: "hs37d5.fa.gz", build: "hg19", status: "installed", size_bytes: 900_000_000 },
    { code: "T2Tv20", file: "chm13v2.0_maskedY.fa.gz", build: "t2t", status: "missing", size_bytes: 0 },
    { code: "T2Tv20u", file: "chm13v2.0.fa.gz", build: "t2t", status: "installed", size_bytes: 3_050_000_000 },
  ];
  const local = new Map([
    [
      "hs38.fa.gz",
      {
        name: "hs38.fa.gz",
        faiIndex: true,
        gziIndex: true,
        bwaIndex: false,
        bwaMem2Index: false,
        bwaMem3Index: false,
      },
    ],
    [
      "hs37d5.fa.gz",
      {
        name: "hs37d5.fa.gz",
        faiIndex: true,
        gziIndex: true,
        bwaIndex: false,
        bwaMem2Index: false,
        bwaMem3Index: false,
      },
    ],
    [
      "chm13v2.0.fa.gz",
      {
        name: "chm13v2.0.fa.gz",
        faiIndex: true,
        gziIndex: true,
        bwaIndex: false,
        bwaMem2Index: false,
        bwaMem3Index: false,
      },
    ],
  ]);
  const people = [
    {
      id: "alex",
      name: "Alex",
      files: [
        {
          id: "f-stem",
          name: "stem.bam",
          tag: "BAM",
          build: "GRCh38",
          ref: "/refs/hs38.fa",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-alias",
          name: "alias.bam",
          tag: "BAM",
          build: "GRCh38",
          ref: "GRCh38",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-t2t-cram",
          name: "t2t.cram",
          tag: "CRAM",
          build: "T2T",
          ref: "T2T-CHM13v2.0",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-chm13-bare-cram",
          name: "chm13-bare.cram",
          tag: "CRAM",
          build: "T2T",
          ref: "CHM13v2.0",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-chm13-explicit-cram",
          name: "chm13-explicit.cram",
          tag: "CRAM",
          build: "T2T",
          ref: "chm13v2.0.fa.gz",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-gvcf-covered",
          name: "covered.g.vcf.gz",
          tag: "gVCF",
          build: "hg38",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-cram-unmatched",
          name: "unmatched.cram",
          tag: "CRAM",
          build: "hg38",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-custom-bam",
          name: "custom.bam",
          tag: "BAM",
          build: "hg38",
          ref: "my_custom_model_v9",
          size_gb: 1,
          status: "ready" as const,
        },
        {
          id: "f-custom-cram",
          name: "custom.cram",
          tag: "CRAM",
          build: "hg38",
          ref: "my_custom_model_v9",
          size_gb: 1,
          status: "ready" as const,
        },
      ],
    },
  ];

  const needed = referenceUsage(people, [], catalog, local);
  const matchedIds = new Set(needed.flatMap(({ uses }) => uses.map(({ file }) => file.id)));
  assert.ok(matchedIds.has("f-stem"), "FASTA path/stem should match hs38.fa.gz");
  assert.ok(matchedIds.has("f-chm13-explicit-cram"), "Explicit FASTA filename chm13v2.0.fa.gz should match T2Tv20u");
  assert.equal(
    matchedIds.has("f-alias"),
    false,
    "Bare GRCh38 BAM alias must not collide with Ensembl catalog code GRCh38 or fabricate Needed-by"
  );
  assert.equal(
    matchedIds.has("f-t2t-cram"),
    false,
    "Build-only CRAM alias T2T-CHM13v2.0 must never resolve across masked vs unmasked Y PAR T2T models"
  );
  assert.equal(
    matchedIds.has("f-chm13-bare-cram"),
    false,
    "Bare CHM13v2.0 CRAM alias must never match chm13v2.0.fa.gz by stem"
  );

  const unmatched = unmatchedReferences(people, [], needed, catalog, local);
  const unmatchedIds = new Set(unmatched.flatMap(({ uses }) => uses.map(({ file }) => file.id)));
  assert.equal(
    unmatchedIds.has("f-alias"),
    false,
    "Non-CRAM build alias with an installed GRCh38 genome is exempted from unmatched"
  );
  assert.equal(
    unmatchedIds.has("f-gvcf-covered"),
    false,
    "Non-CRAM with installed canonical build should not be flagged"
  );
  assert.ok(unmatchedIds.has("f-t2t-cram"), "CRAM with ambiguous T2T-CHM13v2.0 alias must stay unmatched");
  assert.ok(unmatchedIds.has("f-chm13-bare-cram"), "CRAM with bare CHM13v2.0 alias must stay unmatched");
  assert.ok(unmatchedIds.has("f-cram-unmatched"), "CRAM without exact ref must stay unmatched");
  assert.ok(unmatchedIds.has("f-custom-bam"), "BAM with unrecognized custom ref must stay unmatched");
  assert.ok(unmatchedIds.has("f-custom-cram"), "CRAM with unrecognized custom ref must stay unmatched");
  assert.ok(
    unmatched.every((entry) => entry.uses.length === 1),
    "Unmatched entries stay split per file so BAM and CRAM never collide on one action target"
  );
  assert.deepEqual(unmatched[0]?.personRef, { id: "alex", name: "Alex" });

  // When NO genome for GRCh38 is installed, a build-alias BAM stays unmatched rather than inventing a Needed-by row.
  const missingOnlyCatalog: Inventory["listing"]["genomes"] = [
    { code: "hs38", file: "hs38.fa.gz", build: "hg38", status: "missing", size_bytes: 0 },
  ];
  const noInstalledNeeded = referenceUsage(people, [], missingOnlyCatalog, new Map());
  assert.equal(
    noInstalledNeeded.some(({ uses }) => uses.some(({ file }) => file.id === "f-alias")),
    false
  );
  const noInstalledUnmatched = unmatchedReferences(people, [], noInstalledNeeded, missingOnlyCatalog, new Map());
  assert.ok(
    noInstalledUnmatched.some(({ uses }) => uses.some(({ file }) => file.id === "f-alias")),
    "Non-CRAM build alias stays unmatched when no compatible build genome is installed"
  );
});

test("#2739: installed older T2T draft (T2Tv11) never satisfies an explicit T2T-CHM13v2.0 non-CRAM variant", () => {
  const draftOnlyCatalog: Inventory["listing"]["genomes"] = [
    {
      code: "T2Tv11",
      file: "chm13.draft_v1.1.fasta.gz",
      build: "t2t",
      description: "T2T CHM13 v1.1 (chm13 v1.1; no Y; @AWS)",
      status: "installed",
      size_bytes: 3_000_000_000,
    },
  ];
  const draftLocal = new Map([
    [
      "chm13.draft_v1.1.fasta.gz",
      {
        name: "chm13.draft_v1.1.fasta.gz",
        faiIndex: true,
        gziIndex: true,
        bwaIndex: false,
        bwaMem2Index: false,
        bwaMem3Index: false,
      },
    ],
  ]);
  const v2People = [
    {
      id: "alex",
      name: "Alex",
      files: [
        {
          id: "f-v2-vcf",
          name: "alex-v2.vcf.gz",
          tag: "VCF",
          build: "T2T-CHM13v2.0",
          size_gb: 0.5,
          status: "ready" as const,
        },
        {
          id: "f-v2-bam",
          name: "alex-v2.bam",
          tag: "BAM",
          build: "t2t",
          ref: "CHM13v2.0",
          size_gb: 1,
          status: "ready" as const,
        },
      ],
    },
  ];
  const needed = referenceUsage(v2People, [], draftOnlyCatalog, draftLocal);
  assert.equal(needed.length, 0);
  const unmatched = unmatchedReferences(v2People, [], needed, draftOnlyCatalog, draftLocal);
  assert.deepEqual(
    unmatched.flatMap(({ uses }) => uses.map(({ file }) => file.id)),
    ["f-v2-vcf", "f-v2-bam"]
  );
});

test("#2739: filterDataRows searches collapsed note and scopeNote details", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: {
        spliceai: { hg38: { installed: false }, hg19: { installed: false } },
      },
      managedResources: {
        hg38: { "microarray-targets": "installed" },
        hg19: { "microarray-targets": "missing" },
      },
      vepCache: { versions: [] },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    downloadsAvailable: true,
  };
  const rows = buildDataRows(inventory, []);
  const byNote = filterDataRows(rows, "all", "BaseSpace");
  assert.deepEqual(
    byNote.map((row) => row.id),
    ["annotation-spliceai"]
  );
  const byScope = filterDataRows(rows, "all", "all builds shown");
  assert.ok(byScope.some((row) => row.id === "microarray-targets"));
});

test("hg18 (NCBI36) legacy reference builds valid catalog row ordered after GRCh37/GRCh38/T2T", () => {
  assert.deepEqual(["hg18", "t2t", "hg38", "hg19"].sort(compareBuildKey), ["hg19", "hg38", "t2t", "hg18"]);
  assert.deepEqual(["NCBI36", "GRCh38", "GRCh37"].sort(compareBuildKey), ["GRCh37", "GRCh38", "NCBI36"]);

  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: {},
      managedResources: {},
      vepCache: { versions: [] },
    },
    listing: {
      genomes: [
        {
          code: "hg19",
          tag: "hg19h",
          source: "GitHub",
          file: "hg19.fa.gz",
          url: "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-genomes-1/hg19.fa.gz",
          description: "hg19 Yoruba (@UCSC; used by Dante in 2018)",
          build: "hg19",
          sn_count: 93,
          y_par_masked: false,
          status: "missing",
          size_bytes: 0,
        },
        {
          code: "GRCh37-",
          tag: "EBI37h",
          source: "GitHub",
          file: "GRCh37.primary_assembly.genome.fa.gz",
          url: "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-genomes-1/GRCh37.primary_assembly.genome.fa.gz",
          description: "GRCh37- (EBI Gencode Base Build 37 Model; @EU EBI) (primary)",
          build: "hg19",
          sn_count: 84,
          y_par_masked: true,
          status: "missing",
          size_bytes: 0,
        },
        {
          code: "hg18",
          tag: "hg18h",
          source: "UCSC",
          file: "hg18.fa.gz",
          url: "https://hgdownload.soe.ucsc.edu/goldenPath/hg18/bigZips/hg18.fa.gz",
          description: "hg18 NCBI Build 36 / March 2006 (Yoruba chrM; @UCSC; legacy)",
          build: "hg18",
          sn_count: 49,
          y_par_masked: false,
          status: "missing",
          size_bytes: 0,
        },
      ],
    },
    removalAllowed: false,
    downloadsAvailable: true,
  };

  const rows = buildGenomeRows(inventory, [], [], null);
  const hg18 = rows.find((row) => row.code === "hg18");
  assert.ok(hg18, "hg18 row should be present");
  assert.equal(hg18.build, "Build 36");
  assert.deepEqual(
    filterGenomeRows(rows, "all", "NCBI36").map((row) => row.code),
    ["hg18"]
  );
  assert.deepEqual(
    filterGenomeRows(rows, "all", "build 36").map((row) => row.code),
    ["hg18"]
  );
  assert.equal(hg18.supportedDownload, true);
  assert.equal(hg18.catalog?.url, "https://hgdownload.soe.ucsc.edu/goldenPath/hg18/bigZips/hg18.fa.gz");
  assert.equal(hg18.catalog?.sn_count, 49);
  assert.equal(hg18.catalog?.y_par_masked, false);
  assert.match(hg18.description, /Build 36/);
  assert.deepEqual(
    rows.map((row) => row.code),
    ["hg19", "GRCh37-", "hg18"]
  );
});

test("#2835: desktop downloads retain the wrapper and selector for resource routing", async (t) => {
  const calls: { path: string; body: unknown }[] = [];
  installDesktopGlobals(
    t,
    () => (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input instanceof Request ? input.url : input.toString(), "http://local.invalid");
      const path = url.pathname + url.search;
      calls.push({ path, body: JSON.parse(typeof init?.body === "string" ? init.body : "null") });
      return Promise.resolve(Response.json({ job: { id: "download-job" } }));
    },
    "tok-1"
  );
  for (const kind of [
    "reference",
    "resource",
    "analysis",
    "example",
    "example-tag",
    "example-all",
  ] satisfies DownloadSelection["kind"][]) {
    const result = await downloadReference({ kind, id: "selected", label: "Selected" }, "approval", undefined);
    assert.deepEqual(result, { kind: "started", id: "download-job" });
    assert.deepEqual(calls.at(-1), {
      path: "/api/next/references/download",
      body: { kind, id: "selected", approval: "approval" },
    });
  }
});

test("#2976: referenceIndexes lists each saved minimap2 preset", () => {
  const row = {
    name: "hs38.fa.gz",
    faiIndex: true,
    bwaIndex: true,
    bwaMem2Index: false,
    bwaMem3Index: false,
    minimap2Indexes: ["map-ont", "map-pb"],
  };
  assert.equal(referenceIndexes(row), "FASTA (partial) · BWA · minimap2 map-ont · minimap2 map-pb");
});
