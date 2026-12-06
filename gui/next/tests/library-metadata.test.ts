import assert from "node:assert/strict";
import test from "node:test";
import { LibraryError } from "../src/library-edit.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { activeLocale, setLocale } from "../src/locale.ts";
import {
  canBePrimary,
  metaText,
  nextFileOrigin,
  personSummaryLine,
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
