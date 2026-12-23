import assert from "node:assert/strict";
import test from "node:test";
import { importedFilesNotListed } from "../src/folder-scan-import.ts";
import type { GenomeFile, Library } from "../src/library.ts";

const file = (location: string): GenomeFile => ({
  id: location,
  name: "sample.bam",
  location,
  tag: "BAM",
  size_gb: 1,
  status: "ready",
});

test("folder import omissions compare assigned and unassigned locations without hiding case-sensitive paths", () => {
  const imported = [
    {
      id: "p",
      name: "Imported",
      created: true,
      added: ["/data/seen.bam", "C:\\Data\\seen.bam", "/data/Seen.bam", "/data/missing.bam", "/data/missing.bam"],
    },
  ];
  const library: Library = {
    people: [{ id: "p", name: "Existing", files: [file("/data/seen.bam")] }],
    unassigned: [file("c:/data/seen.bam")],
    unlisted: [file("/data/missing.bam")],
    truncated: true,
  };
  assert.deepEqual(importedFilesNotListed(imported, library), ["/data/Seen.bam", "/data/missing.bam"]);
  assert.deepEqual(importedFilesNotListed(imported, { ...library, truncated: false }), []);
  assert.deepEqual(importedFilesNotListed(imported, undefined), []);
});
