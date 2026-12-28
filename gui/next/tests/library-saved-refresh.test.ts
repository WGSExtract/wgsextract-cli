import assert from "node:assert/strict";
import test from "node:test";
import { LibrarySavedRefreshRequired, removePerson, register } from "../src/library-edit.ts";
import { removeOutputsErrorMessage } from "../src/routes/library/metadata-text.ts";
import { text } from "../src/strings.ts";

test("#3171: saved removal preserves deletions and offers refresh, not replay", async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });
  const receipt = { version: "b".repeat(64), refresh_required: true, deleted: ["output.vcf"] };
  let calls = 0;
  globalThis.fetch = () => {
    calls++;
    return Promise.resolve(Response.json(receipt));
  };
  await assert.rejects(removePerson("a".repeat(32), "b".repeat(64), new AbortController().signal), (error: unknown) => {
    assert.ok(error instanceof LibrarySavedRefreshRequired);
    assert.deepEqual(error.receipt, receipt);
    assert.deepEqual(removeOutputsErrorMessage(error), { stale: true, message: text.librarySavedRefreshRequired });
    return true;
  });
  assert.equal(calls, 1);
});

test("#3171: registration returns committed IDs with the stale reviewed version", async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });
  const receipt = {
    version: "d".repeat(64),
    refresh_required: true,
    person_id: "a".repeat(32),
    file_id: "b".repeat(64),
  };
  globalThis.fetch = () => Promise.resolve(Response.json(receipt));
  const result = await register(
    { root: "root", path: "sample.vcf", name: "sample.vcf", kind: "VCF", file_version: "c".repeat(64) },
    { name: "Person" },
    "d".repeat(64),
    new AbortController().signal
  );
  assert.equal(result.version, "d".repeat(64));
  assert.deepEqual(result, receipt);
});
