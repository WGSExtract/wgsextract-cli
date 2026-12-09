import assert from "node:assert/strict";
import test from "node:test";
import { LibraryError } from "../src/library-edit.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { activeLocale, setLocale } from "../src/locale.ts";
import {
  canBePrimary,
  canSetPrimary,
  fastqMate,
  metaText,
  nextFileOrigin,
  personSummaryLine,
  preferredAlignment,
  primaryTargets,
  removeOutputsErrorMessage,
} from "../src/routes/library/metadata-text.ts";

function sampleFile(overrides: Partial<GenomeFile> = {}): GenomeFile {
  return {
    id: "a".repeat(64),
    name: "sample.cram",
    tag: "CRAM",
    size_gb: 1.5,
    status: "ready",
    ...overrides,
  };
}

test("#2199: canBePrimary allows ready alignments, VCFs and FASTQs only", () => {
  assert.equal(canBePrimary(sampleFile({ tag: "CRAM" })), true);
  assert.equal(canBePrimary(sampleFile({ tag: "BAM" })), true);
  assert.equal(canBePrimary(sampleFile({ tag: "VCF" })), true);
  assert.equal(canBePrimary(sampleFile({ tag: "gVCF" })), true);
  assert.equal(canBePrimary(sampleFile({ tag: "FASTQ" })), true);
  assert.equal(canBePrimary(sampleFile({ tag: "RAW" })), false);
  assert.equal(canBePrimary(sampleFile({ tag: "CRAM", status: "being_made" })), false);
});

test("#2199: canSetPrimary and primaryTargets pair FASTQ mates only, never compressed VCF copies", () => {
  const r1 = sampleFile({ id: "1".repeat(64), name: "a_R1.fastq.gz", tag: "FASTQ", primary: true });
  const r2 = sampleFile({ id: "2".repeat(64), name: "a_R2.fastq.gz", tag: "FASTQ" });
  assert.deepEqual(primaryTargets([r1, r2]), [r1, r2]);
  assert.equal(canSetPrimary([r1, r2]), true);
  assert.equal(
    canSetPrimary([
      { ...r1, primary: false },
      { ...r2, primary: true },
    ]),
    true
  );
  assert.equal(canSetPrimary([r1, { ...r2, primary: true }]), false);
  assert.equal(canSetPrimary([r1, { ...r2, status: "being_made" }]), false);

  // Lone R2 FASTQ (no active R1 mate) must not be offered as default; lone R1 and unpaired FASTQ are allowed.
  assert.equal(fastqMate("a_R1.fastq.gz"), 1);
  assert.equal(fastqMate("b_R2.fastq.gz"), 2);
  assert.equal(fastqMate("b_2.fastq.gz"), 2);
  assert.equal(fastqMate("b_2_001.fq.gz"), 2);
  assert.equal(fastqMate("R2.fastq.gz"), 2);
  assert.equal(fastqMate("single.fastq.gz"), undefined);
  assert.equal(fastqMate("sample2.fastq.gz"), undefined);
  assert.equal(canSetPrimary([r2]), false);
  assert.equal(canSetPrimary([sampleFile({ id: "5".repeat(64), name: "b_2_001.fq.gz", tag: "FASTQ" })]), false);
  assert.equal(canSetPrimary([sampleFile({ id: "6".repeat(64), name: "b_R1.fastq.gz", tag: "FASTQ" })]), true);
  assert.equal(canSetPrimary([sampleFile({ id: "7".repeat(64), name: "single.fastq.gz", tag: "FASTQ" })]), true);

  const plainVcf = sampleFile({ id: "3".repeat(64), name: "calls.vcf", tag: "VCF" });
  const gzVcf = sampleFile({ id: "4".repeat(64), name: "calls.vcf.gz", tag: "VCF" });
  assert.deepEqual(primaryTargets([plainVcf, gzVcf]), [plainVcf]);
  assert.equal(canSetPrimary([plainVcf, gzVcf]), true);
  assert.equal(canSetPrimary([{ ...plainVcf, primary: true }, gzVcf]), false);
  assert.equal(canSetPrimary([plainVcf, { ...gzVcf, status: "being_made" }]), true);
});

test("#2199: preferredAlignment selects primary only from validated sources", () => {
  const usableCram = sampleFile({ id: "1".repeat(64), name: "usable.cram", tag: "CRAM" });
  const primaryCram = sampleFile({ id: "2".repeat(64), name: "primary.cram", tag: "CRAM", primary: true });
  const realigned = sampleFile({ id: "3".repeat(64), name: "realigned.cram", tag: "CRAM" });
  // When a broken primary BAM is excluded from validated sources, preferredAlignment falls back cleanly.
  assert.equal(preferredAlignment([usableCram, realigned], [realigned]), realigned);
  assert.equal(preferredAlignment([usableCram], []), undefined);
  assert.equal(preferredAlignment([usableCram, primaryCram], [realigned]), primaryCram);
});

test("#2199: nextFileOrigin toggles between lab and generated", () => {
  assert.equal(nextFileOrigin("lab"), "generated");
  assert.equal(nextFileOrigin(undefined), "generated");
  assert.equal(nextFileOrigin("generated"), "lab");
});

test("#2199: personSummaryLine includes first_tested when set and follows locale", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");

  const person: Person = {
    id: "a".repeat(32),
    name: "Alice",
    relationship: "Self",
    first_tested: "2021-06",
    files: [],
  };
  assert.equal(
    personSummaryLine(person, "2 files", ["Alignment", "Variant calls"]),
    "Self · First tested 2021-06 · 2 files · Alignment · Variant calls"
  );
  assert.equal(
    personSummaryLine({ ...person, first_tested: undefined, relationship: undefined }, "1 file", ["Alignment"]),
    "1 file · Alignment"
  );

  setLocale("de");
  assert.equal(
    personSummaryLine(person, "2 Dateien", ["Alignment"]),
    "Self · Erstmals getestet 2021-06 · 2 Dateien · Alignment"
  );
});

test("#2199: removeOutputsErrorMessage maps server safety errors clearly", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");

  assert.deepEqual(removeOutputsErrorMessage(new LibraryError(409, "library_changed")), {
    stale: true,
    message: "The library changed. Refresh it and review the change before trying again.",
  });
  assert.deepEqual(removeOutputsErrorMessage(new LibraryError(403, "lab_file_protected")), {
    stale: false,
    message: metaText.deleteOutputsLabBlocked,
  });
  assert.deepEqual(removeOutputsErrorMessage(new LibraryError(403, "path_not_allowed")), {
    stale: false,
    message: metaText.deleteOutputsPathBlocked,
  });
  assert.deepEqual(removeOutputsErrorMessage(new LibraryError(403, "destructive")), {
    stale: false,
    message: metaText.deleteOutputsNotAllowed,
  });
  assert.equal(removeOutputsErrorMessage(new Error("boom")).stale, false);
});
