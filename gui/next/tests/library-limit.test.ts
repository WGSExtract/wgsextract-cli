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

test("omitted linked files exclude listed but incompatible files and complete inventories", async () => {
  const { hasOmittedLinkedFiles } = await import("../src/library-limit.ts");
  const library = { truncated: true, people: [], unassigned: [file], unlisted: [] };
  assert.equal(hasOmittedLinkedFiles(library, ["missing"]), true);
  assert.equal(hasOmittedLinkedFiles(library, [file.id]), false);
  assert.equal(hasOmittedLinkedFiles({ ...library, truncated: false }, ["missing"]), false);
  assert.equal(hasOmittedLinkedFiles(undefined, ["missing"]), false);
  assert.equal(hasOmittedLinkedFiles(library, []), false);
});
