import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile, Person } from "../src/library.ts";
import {
  bestSexDetectionSource,
  hasAttemptedAutoSexDetect,
  markAutoSexDetectAttempted,
  needsAutoSexDetection,
  observedSexFromJobResult,
  resetAutoSexDetectAttempts,
  sexDetectAttemptKey,
  sexDetectParams,
} from "../src/routes/library/person-sex-detect.ts";

function file(overrides: Partial<GenomeFile> = {}): GenomeFile {
  const tag = overrides.tag ?? "CRAM";
  const needsIdx = tag === "BAM" || tag === "CRAM" || tag === "VCF" || tag === "gVCF" || tag === "BCF";
  return {
    id: overrides.id ?? "f1",
    name: overrides.name ?? "sample.cram",
    path: overrides.path ?? "/data/byron/sample.cram",
    tag,
    size_gb: overrides.size_gb ?? 12,
    status: overrides.status ?? "ready",
    ...(needsIdx && !("readiness" in overrides) ? { readiness: { index: "present" } } : {}),
    ...overrides,
  };
}

function person(files: GenomeFile[], overrides: Partial<Person> = {}): Person {
  return {
    id: overrides.id ?? "p1",
    name: overrides.name ?? "Byron",
    files,
    ...overrides,
  };
}

test("#2730: bestSexDetectionSource prefers indexed BAM/CRAM > microarray RAW > indexed VCF > dFASTA", () => {
  const dfasta = file({
    id: "df",
    name: "byron.dfna.gz",
    path: "/data/byron/byron.dfna.gz",
    tag: "dFASTA",
    readiness: { index: "present" },
  });
  const vcf = file({ id: "v", name: "byron.vcf.gz", path: "/data/byron/byron.vcf.gz", tag: "VCF" });
  const raw = file({ id: "r", name: "byron_23andme.txt", path: "/data/byron/byron_23andme.txt", tag: "RAW" });
  const cram = file({ id: "c", name: "byron.cram", path: "/data/byron/byron.cram", tag: "CRAM" });

  assert.equal(bestSexDetectionSource(person([dfasta, vcf, raw, cram]))?.id, "c");
  assert.equal(bestSexDetectionSource(person([dfasta, vcf, raw]))?.id, "r");
  assert.equal(bestSexDetectionSource(person([dfasta, vcf]))?.id, "v");
  assert.equal(bestSexDetectionSource(person([dfasta]))?.id, "df");
});

test("#2730: bestSexDetectionSource requires affirmative index readiness (skipping uBAMs, generated unindexed files, and unindexed compressed dFASTA)", () => {
  const online = file({ id: "o", status: "online_only" });
  const making = file({ id: "m", status: "being_made" });
  const fastq = file({ id: "fq", name: "r1.fastq.gz", path: "/data/r1.fastq.gz", tag: "FASTQ" });
  // Unaligned BAM (uBAM) omits readiness.index completely — must NOT be treated as indexed!
  const unalignedBam = file({
    id: "ubam",
    name: "unaligned.bam",
    path: "/data/unaligned.bam",
    tag: "BAM",
    readiness: undefined,
  });
  const unindexedBam = file({
    id: "ub",
    name: "a.bam",
    path: "/data/a.bam",
    tag: "BAM",
    readiness: { index: "missing" },
  });
  const generatedUnindexedBam = file({
    id: "gub",
    name: "gen.bam",
    path: "/data/wgse/gen.bam",
    folder: "wgse",
    origin: "generated",
    tag: "BAM",
    readiness: { index: "missing" },
  });
  const generatedUnindexedVcf = file({
    id: "guv",
    name: "gen.vcf.gz",
    path: "/data/wgse/gen.vcf.gz",
    folder: "wgse",
    origin: "generated",
    tag: "VCF",
    readiness: { index: "stale" },
  });
  const plainVcf = file({
    id: "pv",
    name: "a.vcf",
    path: "/data/a.vcf",
    tag: "VCF",
    readiness: { plain_vcf: true },
  });
  const missingRefCram = file({
    id: "mr",
    name: "a.cram",
    path: "/data/a.cram",
    tag: "CRAM",
    readiness: { index: "present", catalog_reference: "missing" },
  });
  const unindexedCompressedDfasta = file({
    id: "ucdf",
    name: "big.dfna.gz",
    path: "/data/big.dfna.gz",
    tag: "dFASTA",
    size_gb: 0.0005,
    readiness: undefined,
  });
  const largeUnindexedDfasta = file({
    id: "ludf",
    name: "big.dfna",
    path: "/data/big.dfna",
    tag: "dFASTA",
    size_gb: 0.05,
    readiness: undefined,
  });

  assert.equal(
    bestSexDetectionSource(
      person([
        online,
        making,
        fastq,
        unalignedBam,
        unindexedBam,
        generatedUnindexedBam,
        generatedUnindexedVcf,
        plainVcf,
        missingRefCram,
        unindexedCompressedDfasta,
        largeUnindexedDfasta,
      ])
    ),
    undefined
  );

  // Small uncompressed dFASTA (<= 2 MiB) qualifies without an index.
  const smallUncompressedDfasta = file({
    id: "sudf",
    name: "tiny.dfna",
    path: "/data/tiny.dfna",
    tag: "dFASTA",
    size_gb: 0.001,
    readiness: undefined,
  });
  assert.equal(bestSexDetectionSource(person([unindexedCompressedDfasta, smallUncompressedDfasta]))?.id, "sudf");

  // Generated unindexed BAM or uBAM must NOT outrank a ready microarray RAW file.
  const raw = file({ id: "r", name: "kit.txt", path: "/data/kit.txt", tag: "RAW" });
  assert.equal(
    bestSexDetectionSource(person([unalignedBam, generatedUnindexedBam, unindexedBam, missingRefCram, raw]))?.id,
    "r"
  );
});

test("#2730: needsAutoSexDetection triggers ONLY when displayed effective sex is Unknown", () => {
  const f = file();
  assert.equal(needsAutoSexDetection(person([f])), true);
  assert.equal(
    needsAutoSexDetection(
      person([f], {
        sex_evidence: { value: "Unknown", method: "no sex-chromosome evidence", confidence: "low", declared: false },
      })
    ),
    true
  );
  assert.equal(
    needsAutoSexDetection(
      person([f], {
        sex_evidence: { value: "Male", method: "chrX/chrY depth", confidence: "high", declared: false },
      })
    ),
    false
  );
  assert.equal(
    needsAutoSexDetection(
      person([f], {
        sex_evidence: { value: "Male", method: "chrX/chrY depth", confidence: "low", declared: false },
      })
    ),
    false
  );
  assert.equal(
    needsAutoSexDetection(
      person([f], {
        sex_evidence: { value: "Female", method: "declared", confidence: "low", declared: true },
      })
    ),
    false
  );
});

test("#2730: sexDetectAttemptKey deduplicates via sessionStorage + in-memory fallback and sexDetectParams passes raw", () => {
  const store = new Map<string, string>();
  const prevStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  Object.defineProperty(globalThis, "sessionStorage", {
    configurable: true,
    value: {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => store.set(k, v),
      removeItem: (k: string) => store.delete(k),
    },
  });
  try {
    resetAutoSexDetectAttempts();
    const bam = file({ id: "b1", name: "a.bam", path: "/data/a.bam", tag: "BAM", generation: "gen-1" });
    const bamUpdated = file({ id: "b1", name: "a.bam", path: "/data/a.bam", tag: "BAM", generation: "gen-2" });
    const raw = file({ id: "r1", name: "a.txt", path: "/data/a.txt", tag: "RAW" });

    const key1 = sexDetectAttemptKey("p1", bam);
    const key2 = sexDetectAttemptKey("p1", bamUpdated);
    assert.notEqual(key1, key2);
    assert.equal(hasAttemptedAutoSexDetect(key1), false);
    markAutoSexDetectAttempted(key1);
    assert.equal(hasAttemptedAutoSexDetect(key1), true);
    assert.equal(hasAttemptedAutoSexDetect(key2), false);
    assert.ok(store.get("wgse.next.autoSexDetectAttempts")?.includes("gen-1"));

    assert.deepEqual(sexDetectParams(bam), { input: "/data/a.bam" });
    assert.deepEqual(sexDetectParams(raw), { input: "/data/a.txt", raw: true });
  } finally {
    resetAutoSexDetectAttempts();
    if (prevStorage) Object.defineProperty(globalThis, "sessionStorage", prevStorage);
    else delete (globalThis as { sessionStorage?: unknown }).sessionStorage;
  }
});

test("#2730: observedSexFromJobResult prefers details.observed over manual declared metrics.sex", () => {
  assert.equal(
    observedSexFromJobResult({
      metrics: { sex: "Female", declared: true, observed_sex: "Unknown" },
      details: { observed: { value: "Unknown", method: "thin", confidence: "low" } },
    }),
    "Unknown"
  );
  assert.equal(
    observedSexFromJobResult({
      metrics: { sex: "Female", declared: true },
    }),
    undefined
  );
  assert.equal(
    observedSexFromJobResult({
      metrics: { sex: "Male", declared: false },
    }),
    "Male"
  );
});
