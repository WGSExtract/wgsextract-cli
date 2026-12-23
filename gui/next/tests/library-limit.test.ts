import assert from "node:assert/strict";
import test from "node:test";
import { libraryLimitMessage } from "../src/library-limit.ts";
import type { GenomeFile } from "../src/library.ts";
const file: GenomeFile = { id: "f", name: "reads.fastq", tag: "FASTQ", size_gb: 0, status: "ready" };

test("libraryLimitMessage counts listed person and unassigned files, not folders", () => {
  assert.equal(
    libraryLimitMessage(true, [{ id: "p", name: "Synthetic Person", files: [file] }], [file]),
    "The Library stopped after listing 2 files."
  );
  assert.equal(libraryLimitMessage(false, [], []), undefined);
  assert.equal(libraryLimitMessage(true, [], []), "The Library stopped before it listed any files.");
});
