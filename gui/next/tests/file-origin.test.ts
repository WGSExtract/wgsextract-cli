import assert from "node:assert/strict";
import test from "node:test";
import type { SavedResult } from "../src/guided/saved-results.svelte.ts";
import type { Job } from "../src/jobs/api.ts";
import type { GenomeFile } from "../src/library.ts";
import {
  canInspectFile,
  extractFileOrigin,
  formatLabValue,
  formatReadLayout,
  inspectOpForFile,
  isInspectableFile,
  pickBestOriginResult,
} from "../src/routes/library/file-origin.ts";
import { findActiveCalcJob, personCalcParams } from "../src/routes/library/person-calc.ts";

function makeFile(overrides: Partial<GenomeFile> = {}): GenomeFile {
  return {
    id: "file-1",
    name: "sample.cram",
    tag: "CRAM",
    size_gb: 12,
    status: "ready",
    path: "/data/ada/sample.cram",
    ...overrides,
  };
}

function makeSaved(overrides: Partial<SavedResult> = {}): SavedResult {
  return {
    id: "job-1",
    op: "inspect",
    status: "succeeded",
    finished: "2026-12-13T10:00:00Z",
    result: {},
    ...overrides,
  };
}

test("inspectOpForFile maps BAM/CRAM, FASTQ, and VCF/gVCF/BCF to inspect", () => {
  assert.equal(inspectOpForFile({ tag: "BAM" }), "inspect");
  assert.equal(inspectOpForFile({ tag: "CRAM" }), "inspect");
  assert.equal(inspectOpForFile({ tag: "FASTQ" }), "inspect");
  assert.equal(inspectOpForFile({ tag: "VCF" }), "inspect");
  assert.equal(inspectOpForFile({ tag: "gVCF" }), "inspect");
  assert.equal(inspectOpForFile({ tag: "BCF" }), "inspect");
  assert.equal(inspectOpForFile({ tag: "RAW" }), undefined);
});

test("isInspectableFile and canInspectFile enforce remote read-only and online_only safety", () => {
  const ready = makeFile();
  const onlineOnly = makeFile({ status: "online_only" });
  const beingMade = makeFile({ status: "being_made" });
  const unindexed = makeFile({ readiness: { index: "missing" } });
  const compressed = makeFile({ compressed_copy_id: "copy-1" });

  assert.equal(isInspectableFile(ready), true);
  assert.equal(isInspectableFile(onlineOnly), true);
  assert.equal(isInspectableFile(beingMade), false);
  assert.equal(isInspectableFile(compressed), false);

  assert.equal(canInspectFile(ready, true, false), true);
  assert.equal(canInspectFile(unindexed, true, false), true);
  assert.equal(canInspectFile(ready, true, true), false);
  assert.equal(canInspectFile(ready, false, false), false);
  assert.equal(canInspectFile(onlineOnly, true, false), false);
  assert.equal(canInspectFile(makeFile({ path: "relative/sample.bam" }), true, false), false);
});

test("personCalcParams passes cache: false for alignment inspect and scopes per-file jobs", () => {
  assert.deepEqual(personCalcParams("inspect", "/data/ada/sample.cram"), {
    input: "/data/ada/sample.cram",
    detailed: false,
    cache: false,
  });
  assert.deepEqual(personCalcParams("inspect", "/data/ada/sample_R1.fastq.gz"), {
    input: "/data/ada/sample_R1.fastq.gz",
  });
  assert.deepEqual(personCalcParams("inspect", "/data/ada/calls.vcf.gz"), {
    input: "/data/ada/calls.vcf.gz",
  });

  const activeInfo: Job = {
    id: "job-info",
    op: "inspect",
    status: "running",
    created: "2026-12-13T10:00:00Z",
    inputs: { paths: ["/data/ada/sample.cram"] },
  };
  assert.equal(findActiveCalcJob([activeInfo], "inspect", { filePath: "/data/ada/sample.cram" })?.id, "job-info");
  assert.equal(findActiveCalcJob([activeInfo], "inspect", { filePath: "/data/ada/other.cram" }), undefined);
});

test("extractFileOrigin parses structured file_origin metadata and filters legacy non-callers", () => {
  const structured = extractFileOrigin(
    makeSaved({
      id: "job-structured",
      op: "inspect",
      result: {
        details: {
          file_origin: {
            lab: "Dante Labs",
            lab_source: "header",
            machine: "MGI DNB T7 v2x",
            machine_source: "read_name",
            platform: "DNBSEQ",
            aligner: "bwa-mem2 2.2.1",
            flowcell: "E200012345L1",
            run_date: "2025-01-10",
            sample_id: "ADA01",
            reference: "hs38DH [1K38h] (Full), rCRS, 3366 SNs",
            read_length: 149.4,
            paired: true,
            insert_size: 311.2,
          },
        },
      },
    })
  );
  assert.equal(structured?.structured, true);
  assert.equal(structured?.lab, "Dante Labs");
  assert.equal(structured?.labSource, "header");
  assert.equal(structured?.machine, "MGI DNB T7 v2x");
  assert.equal(structured?.platform, "DNBSEQ");
  assert.equal(structured?.aligner, "bwa-mem2 2.2.1");
  assert.equal(structured?.flowcell, "E200012345L1");
  assert.equal(structured?.runDate, "2025-01-10");
  assert.equal(structured?.sampleId, "ADA01");
  assert.equal(structured?.readLength, 149.4);
  assert.equal(structured?.paired, true);
  assert.equal(structured?.insertSize, 311.2);

  // Structured file_origin is authoritative: never backfill paired from layout
  // (e.g. lone R1 without R2) or caller from incidental details.sources!
  const loneR1Receipt = extractFileOrigin(
    makeSaved({
      id: "job-lone-r1",
      op: "inspect",
      result: {
        details: {
          layout: "read 1 only (its R2 file is missing)",
          file_origin: {
            lab: "Nebula Genomics",
            lab_source: "filename",
            machine: "MGI DNB T7 v2x",
            read_length: 150,
          },
        },
      },
    })
  );
  assert.equal(loneR1Receipt?.paired, undefined);
  assert.equal(loneR1Receipt ? formatReadLayout(loneR1Receipt) : undefined, "150 bp");

  const structuredIncidentalVcf = extractFileOrigin(
    makeSaved({
      id: "job-vcf-incidental",
      op: "inspect",
      result: {
        details: {
          sources: ["Clair3"],
          file_origin: {
            reference: "GRCh38",
            sample_count: 1,
          },
        },
      },
    })
  );
  assert.equal(structuredIncidentalVcf?.caller, undefined);
  assert.equal(structuredIncidentalVcf?.reference, "GRCh38");

  // Legacy VCF receipt with only filtering utilities must NOT surface them as variant callers.
  const utilityOnlyVcf = extractFileOrigin(
    makeSaved({
      id: "job-vcf-util",
      op: "inspect",
      result: {
        details: {
          sources: ["bcftools view 1.19", "GATK VariantFiltration"],
          reference_build: "GRCh38",
        },
      },
    })
  );
  assert.equal(utilityOnlyVcf?.caller, undefined);
  assert.equal(utilityOnlyVcf?.reference, "GRCh38");

  // Legacy VCF receipt skips utilities and picks the actual caller.
  const mixedVcf = extractFileOrigin(
    makeSaved({
      id: "job-vcf-caller",
      op: "inspect",
      result: {
        details: {
          sources: ["bcftools view 1.19", "GATK HaplotypeCaller 4.5.0.0"],
        },
      },
    })
  );
  assert.equal(mixedVcf?.caller, "GATK HaplotypeCaller 4.5.0.0");

  // Legacy saved coverage receipt without structured file_origin still surfaces verified facts.
  const legacyCoverage = extractFileOrigin(
    makeSaved({
      id: "job-cov",
      op: "info/calculate-coverage",
      result: {
        metrics: {
          sequencer: "Illumina Novaseq 6000",
          avg_read_len: 150,
          is_paired: true,
          avg_insert_size: 350,
          reference_model: "hs38DH",
        },
      },
    })
  );
  assert.equal(legacyCoverage?.structured, false);
  assert.equal(legacyCoverage?.machine, "Illumina Novaseq 6000");
  assert.equal(legacyCoverage?.readLength, 150);
  assert.equal(legacyCoverage?.paired, true);
  assert.equal(legacyCoverage?.insertSize, 350);
  assert.equal(legacyCoverage?.reference, "hs38DH");

  // Unknown placeholders produce no phantom facts.
  assert.equal(
    extractFileOrigin(
      makeSaved({
        result: {
          metrics: { sequencer: "Unknown", reference_model: "Unknown, 0 SNs" },
        },
      })
    ),
    undefined
  );
});

test("pickBestOriginResult prefers structured file_origin over older unstructured coverage", () => {
  const legacyCov = makeSaved({
    id: "cov-newer",
    op: "info/calculate-coverage",
    finished: "2026-12-14T10:00:00Z",
    result: { metrics: { sequencer: "Illumina Novaseq 6000" } },
  });
  const structuredInfo = makeSaved({
    id: "info-structured",
    op: "inspect",
    finished: "2026-12-13T10:00:00Z",
    result: {
      details: {
        file_origin: { lab: "BGI", lab_source: "header", machine: "DNBSEQ-T7", aligner: "bwa-mem2 2.2.1" },
      },
    },
  });
  assert.equal(pickBestOriginResult([legacyCov, structuredInfo], "inspect")?.jobId, "info-structured");
});

test("formatLabValue and formatReadLayout format provenance labels and read metrics", () => {
  assert.equal(formatLabValue("BGI", "header"), "BGI (from header)");
  assert.equal(formatLabValue("Dante Labs", "read_name"), "Dante Labs (from read names)");
  assert.equal(formatLabValue("Nebula Genomics", "filename"), "Nebula Genomics (from filename)");
  assert.equal(formatLabValue("Broad"), "Broad");

  assert.equal(
    formatReadLayout({ readLength: 149.4, paired: true, insertSize: 311.2 }),
    "149 bp · Paired-end (311 bp insert)"
  );
  assert.equal(formatReadLayout({ readLength: 150, paired: true }), "150 bp · Paired-end");
  assert.equal(formatReadLayout({ readLength: 15200, paired: false }), "15,200 bp · Single-end");
  assert.equal(formatReadLayout({ readLength: 100 }), "100 bp");
  assert.equal(formatReadLayout({}), undefined);
});
