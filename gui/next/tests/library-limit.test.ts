import assert from "node:assert/strict";
import test from "node:test";
import { libraryLimitMessage } from "../src/library-limit.ts";
import type { GenomeFile } from "../src/library.ts";
const file: GenomeFile = { id: "f", name: "reads.fastq", tag: "FASTQ", size_gb: 0, status: "ready" };

test("libraryLimitMessage counts listed person and unassigned files, not folders", () => {
  assert.equal(
    libraryLimitMessage(true, [{ id: "p", name: "Synthetic Person", files: [file] }], [file]),
    "Listed files: 2. The Library scan reached its limit; more files or folders remain. Some people and files may not be listed. Choose a folder further down to find them."
  );
  assert.equal(libraryLimitMessage(false, [], []), undefined);
  assert.equal(
    libraryLimitMessage(true, [], []),
    "Listed files: 0. The Library scan reached its limit; more files or folders remain. Some people and files may not be listed. Choose a folder further down to find them."
  );
});
