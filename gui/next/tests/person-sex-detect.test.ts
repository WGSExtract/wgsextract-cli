import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile, Person } from "../src/library.ts";
import {
  bestSexDetectionSource,
  hasAttemptedAutoSexDetect,
  markAutoSexDetectAttempted,
  needsAutoSexDetection,
  resetAutoSexDetectAttempts,
  sexDetectAttemptKey,
  sexDetectParams,
} from "../src/routes/library/person-sex-detect.ts";

function file(overrides: Partial<GenomeFile> = {}): GenomeFile {
  return {
    id: overrides.id ?? "f1",
    name: overrides.name ?? "sample.cram",
    path: overrides.path ?? "/data/byron/sample.cram",
    tag: overrides.tag ?? "CRAM",
    size_gb: overrides.size_gb ?? 12,
    status: overrides.status ?? "ready",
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
  const dfasta = file({ id: "df", name: "byron.dfna.gz", path: "/data/byron/byron.dfna.gz", tag: "dFASTA" });
  const vcf = file({ id: "v", name: "byron.vcf.gz", path: "/data/byron/byron.vcf.gz", tag: "VCF" });
  const raw = file({ id: "r", name: "byron_23andme.txt", path: "/data/byron/byron_23andme.txt", tag: "RAW" });
  const cram = file({ id: "c", name: "byron.cram", path: "/data/byron/byron.cram", tag: "CRAM" });

  assert.equal(bestSexDetectionSource(person([dfasta, vcf, raw, cram]))?.id, "c");
  assert.equal(bestSexDetectionSource(person([dfasta, vcf, raw]))?.id, "r");
  assert.equal(bestSexDetectionSource(person([dfasta, vcf]))?.id, "v");
  assert.equal(bestSexDetectionSource(person([dfasta]))?.id, "df");
});

test("#2730: bestSexDetectionSource skips online_only, being_made, FASTQ, unindexed alignments/VCFs and missing-ref CRAMs", () => {
  const online = file({ id: "o", status: "online_only" });
  const making = file({ id: "m", status: "being_made" });
  const fastq = file({ id: "fq", name: "r1.fastq.gz", path: "/data/r1.fastq.gz", tag: "FASTQ" });
  const unindexedBam = file({
    id: "ub",
    name: "a.bam",
    path: "/data/a.bam",
    tag: "BAM",
    readiness: { index: "missing" },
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
    readiness: { catalog_reference: "missing" },
  });

  assert.equal(
    bestSexDetectionSource(person([online, making, fastq, unindexedBam, plainVcf, missingRefCram])),
    undefined
  );

  // When a microarray RAW file exists beside an unindexed BAM or missing-ref CRAM, pick the RAW file.
  const raw = file({ id: "r", name: "kit.txt", path: "/data/kit.txt", tag: "RAW" });
  assert.equal(bestSexDetectionSource(person([unindexedBam, missingRefCram, raw]))?.id, "r");
});

test("#2730: needsAutoSexDetection returns true only when no supported observed or declared sex is known", () => {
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
        sex_evidence: { value: "Female", method: "declared", confidence: "low", declared: true },
      })
    ),
    false
  );
});

test("#2730: sexDetectAttemptKey deduplicates per person+file+stamp and sexDetectParams passes raw for RAW files", () => {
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

  assert.deepEqual(sexDetectParams(bam), { input: "/data/a.bam" });
  assert.deepEqual(sexDetectParams(raw), { input: "/data/a.txt", raw: true });
});
