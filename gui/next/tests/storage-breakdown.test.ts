import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile } from "../src/library.ts";
import {
  classifyStorageCategory,
  STORAGE_CATEGORY_ORDER,
  summarizeStorageBreakdown,
  type StorageFileInput,
} from "../src/routes/library/storage-breakdown.ts";

function makeFile(overrides: Partial<GenomeFile> & { id: string; tag: string }): GenomeFile {
  return {
    name: `${overrides.id}.dat`,
    size_gb: 1,
    status: "ready",
    ...overrides,
  };
}

test("#2741: classifyStorageCategory maps all six file-type categories from tag or kind", () => {
  assert.equal(classifyStorageCategory({ tag: "CRAM" }), "alignment");
  assert.equal(classifyStorageCategory({ tag: "BAM" }), "alignment");
  assert.equal(classifyStorageCategory({ kind: "cram" }), "alignment");
  assert.equal(classifyStorageCategory({ kind: "BAM" }), "alignment");

  assert.equal(classifyStorageCategory({ tag: "FASTQ" }), "fastq");
  assert.equal(classifyStorageCategory({ kind: "fastq" }), "fastq");

  assert.equal(classifyStorageCategory({ tag: "VCF" }), "variant");
  assert.equal(classifyStorageCategory({ tag: "gVCF" }), "variant");
  assert.equal(classifyStorageCategory({ tag: "BCF" }), "variant");
  assert.equal(classifyStorageCategory({ kind: "gVCF" }), "variant");

  assert.equal(classifyStorageCategory({ tag: "RAW" }), "microarray");
  assert.equal(classifyStorageCategory({ kind: "RAW" }), "microarray");
  assert.equal(classifyStorageCategory({ tag: "KIT" }), "microarray");
  assert.equal(classifyStorageCategory({ tag: "MICROARRAY" }), "microarray");

  assert.equal(classifyStorageCategory({ tag: "dFASTA" }), "dfasta");
  assert.equal(classifyStorageCategory({ tag: "DFNA" }), "dfasta");
  assert.equal(classifyStorageCategory({ kind: "dfasta" }), "dfasta");

  assert.equal(classifyStorageCategory({ tag: "hFASTA" }), "hfasta");
  assert.equal(classifyStorageCategory({ tag: "HFASTA" }), "hfasta");
  assert.equal(classifyStorageCategory({ tag: "HFNA" }), "hfasta");
  assert.equal(classifyStorageCategory({ kind: "hfasta" }), "hfasta");

  assert.equal(classifyStorageCategory({ tag: "BAI" }), "other");
  assert.equal(classifyStorageCategory({ tag: "BED" }), "other");
  assert.equal(classifyStorageCategory({ tag: "unknown" }), "other");
  assert.equal(classifyStorageCategory({}), "other");
});

test("#2741: summarizeStorageBreakdown aggregates all six categories, sorts by bytes descending, and sums shares to 1", () => {
  const files: StorageFileInput[] = [
    makeFile({ id: "fq-r1", tag: "FASTQ", size_gb: 38.9 }),
    makeFile({ id: "fq-r2", tag: "FASTQ", size_gb: 38.9 }),
    makeFile({ id: "cram-1", tag: "CRAM", size_gb: 20.0 }),
    makeFile({ id: "bam-1", tag: "BAM", size_gb: 11.5 }),
    makeFile({ id: "vcf-1", tag: "VCF", size_gb: 0.7 }),
    makeFile({ id: "gvcf-1", tag: "gVCF", size_gb: 0.5 }),
    makeFile({ id: "raw-1", tag: "RAW", size_gb: 0.0274 }),
    makeFile({ id: "dfasta-1", tag: "dFASTA", size_gb: 0.45 }),
    { id: "sidecar-1", kind: "CRAI", size_bytes: 5_000_000, status: "ready" },
  ];

  const breakdown = summarizeStorageBreakdown(files);

  assert.equal(breakdown.totalCount, 9);
  assert.equal(breakdown.totalBytes, 110_982_400_000);
  assert.equal(breakdown.onlineOnlyCount, 0);
  assert.equal(breakdown.onlineOnlyBytes, 0);

  assert.deepEqual(
    breakdown.categories.map(({ id, count, bytes }) => ({ id, count, bytes })),
    [
      { id: "fastq", count: 2, bytes: 77_800_000_000 },
      { id: "alignment", count: 2, bytes: 31_500_000_000 },
      { id: "variant", count: 2, bytes: 1_200_000_000 },
      { id: "dfasta", count: 1, bytes: 450_000_000 },
      { id: "microarray", count: 1, bytes: 27_400_000 },
      { id: "other", count: 1, bytes: 5_000_000 },
    ]
  );

  const shareSum = breakdown.categories.reduce((sum, category) => sum + category.share, 0);
  assert.ok(Math.abs(shareSum - 1) < 1e-12, `Expected shares to sum to 1, got ${shareSum}`);
  for (const category of breakdown.categories) {
    assert.ok(Number.isFinite(category.share) && category.share > 0 && category.share <= 1);
  }
});

test("#2741: summarizeStorageBreakdown breaks equal-byte ties deterministically by canonical order", () => {
  const files: StorageFileInput[] = [
    makeFile({ id: "other-1", tag: "BED", size_gb: 2 }),
    makeFile({ id: "hfasta-1", tag: "hFASTA", size_gb: 2 }),
    makeFile({ id: "dfasta-1", tag: "dFASTA", size_gb: 2 }),
    makeFile({ id: "raw-1", tag: "RAW", size_gb: 2 }),
    makeFile({ id: "vcf-1", tag: "VCF", size_gb: 2 }),
    makeFile({ id: "bam-1", tag: "BAM", size_gb: 2 }),
    makeFile({ id: "fq-1", tag: "FASTQ", size_gb: 2 }),
  ];

  const breakdown = summarizeStorageBreakdown(files);
  assert.deepEqual(
    breakdown.categories.map(({ id }) => id),
    [...STORAGE_CATEGORY_ORDER]
  );
  assert.equal(breakdown.totalBytes, 14_000_000_000);
});

test("#2741: summarizeStorageBreakdown deduplicates ids, skips being_made, tracks online_only, and handles zero/invalid sizes without NaN", () => {
  const files: StorageFileInput[] = [
    makeFile({ id: "dup-1", tag: "CRAM", size_gb: 10 }),
    makeFile({ id: "dup-1", tag: "CRAM", size_gb: 10 }),
    makeFile({ id: "making-1", tag: "FASTQ", size_gb: 40, status: "being_made" }),
    makeFile({ id: "cloud-known", tag: "FASTQ", size_gb: 50, status: "online_only" }),
    { id: "cloud-unknown", kind: "CRAM", size_bytes: 0, status: "online_only" },
    makeFile({ id: "zero-1", tag: "VCF", size_gb: 0 }),
    makeFile({ id: "nan-1", tag: "RAW", size_gb: Number.NaN }),
    makeFile({ id: "neg-1", tag: "dFASTA", size_gb: -3 }),
    { id: "missing-size", kind: "VCF", status: "ready" },
  ];

  const breakdown = summarizeStorageBreakdown(files);
  assert.equal(breakdown.totalCount, 1);
  assert.equal(breakdown.totalBytes, 10_000_000_000);
  assert.equal(breakdown.onlineOnlyCount, 2);
  assert.equal(breakdown.onlineOnlyBytes, 50_000_000_000);
  assert.deepEqual(breakdown.categories, [{ id: "alignment", count: 1, bytes: 10_000_000_000, share: 1 }]);
});

test("#2741: summarizeStorageBreakdown resolves duplicate IDs deterministically regardless of input order", () => {
  const beingMade = makeFile({ id: "same-id", tag: "CRAM", size_gb: 25, status: "being_made" });
  const ready = makeFile({ id: "same-id", tag: "CRAM", size_gb: 10, status: "ready" });
  const readyLarger = makeFile({ id: "same-id", tag: "CRAM", size_gb: 14, status: "ready" });
  const zeroLocal = makeFile({ id: "same-id", tag: "CRAM", size_gb: 0, status: "ready" });
  const onlineKnown = makeFile({ id: "same-id", tag: "CRAM", size_gb: 30, status: "online_only" });
  const onlineUnknown = makeFile({ id: "same-id", tag: "CRAM", size_gb: 0, status: "online_only" });

  // [being_made, ready] and [ready, being_made] both yield the ready row
  const expectedReady = {
    categories: [{ id: "alignment", count: 1, bytes: 10_000_000_000, share: 1 }],
    totalCount: 1,
    totalBytes: 10_000_000_000,
    onlineOnlyCount: 0,
    onlineOnlyBytes: 0,
  };
  assert.deepEqual(summarizeStorageBreakdown([beingMade, ready]), expectedReady);
  assert.deepEqual(summarizeStorageBreakdown([ready, beingMade]), expectedReady);

  // [zero-byte, measured] and [measured, zero-byte] both yield the measured row
  assert.deepEqual(summarizeStorageBreakdown([zeroLocal, ready]), expectedReady);
  assert.deepEqual(summarizeStorageBreakdown([ready, zeroLocal]), expectedReady);

  // [online_only, measured] and [measured, online_only] both prefer measured local over online-only
  assert.deepEqual(summarizeStorageBreakdown([onlineKnown, ready]), expectedReady);
  assert.deepEqual(summarizeStorageBreakdown([ready, onlineKnown]), expectedReady);

  // Two measured local entries sharing an ID prefer the larger measured size regardless of order
  const expectedLarger = {
    categories: [{ id: "alignment", count: 1, bytes: 14_000_000_000, share: 1 }],
    totalCount: 1,
    totalBytes: 14_000_000_000,
    onlineOnlyCount: 0,
    onlineOnlyBytes: 0,
  };
  assert.deepEqual(summarizeStorageBreakdown([ready, readyLarger]), expectedLarger);
  assert.deepEqual(summarizeStorageBreakdown([readyLarger, ready]), expectedLarger);

  // Online-only wins over zero-byte local, and larger online-only size wins regardless of order
  const expectedOnline = {
    categories: [],
    totalCount: 0,
    totalBytes: 0,
    onlineOnlyCount: 1,
    onlineOnlyBytes: 30_000_000_000,
  };
  assert.deepEqual(summarizeStorageBreakdown([zeroLocal, onlineUnknown, onlineKnown]), expectedOnline);
  assert.deepEqual(summarizeStorageBreakdown([onlineKnown, onlineUnknown, zeroLocal]), expectedOnline);

  // Equal-size ready rows sharing an ID break ties deterministically by canonical category rank (FASTQ < alignment)
  const readyFastq = makeFile({ id: "same-id", tag: "FASTQ", size_gb: 10, status: "ready" });
  const expectedFastq = {
    categories: [{ id: "fastq", count: 1, bytes: 10_000_000_000, share: 1 }],
    totalCount: 1,
    totalBytes: 10_000_000_000,
    onlineOnlyCount: 0,
    onlineOnlyBytes: 0,
  };
  assert.deepEqual(summarizeStorageBreakdown([ready, readyFastq]), expectedFastq);
  assert.deepEqual(summarizeStorageBreakdown([readyFastq, ready]), expectedFastq);
});

test("#2741: summarizeStorageBreakdown returns empty breakdown for empty or zero-byte inputs", () => {
  assert.deepEqual(summarizeStorageBreakdown([]), {
    categories: [],
    totalCount: 0,
    totalBytes: 0,
    onlineOnlyCount: 0,
    onlineOnlyBytes: 0,
  });

  const allUnavailable = summarizeStorageBreakdown([
    makeFile({ id: "m1", tag: "CRAM", size_gb: 12, status: "being_made" }),
    makeFile({ id: "z1", tag: "VCF", size_gb: 0 }),
    makeFile({ id: "c1", tag: "FASTQ", size_gb: 0, status: "online_only" }),
  ]);
  assert.deepEqual(allUnavailable, {
    categories: [],
    totalCount: 0,
    totalBytes: 0,
    onlineOnlyCount: 1,
    onlineOnlyBytes: 0,
  });
});
