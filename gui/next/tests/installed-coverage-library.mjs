import assert from "node:assert/strict";

export const libraryPersonRow = (page, name) =>
  page
    .getByRole("table", { name: "Library", exact: true })
    .getByRole("row")
    .filter({ has: page.getByRole("link", { name, exact: true }) });

/** The rounded Library cell alone cannot distinguish small depths or saved jobs. */
export function assertLibraryCoverage(library, personId, fileId, jobId, outcome) {
  const person = library.people.find(({ id }) => id === personId);
  const file = person?.files.find(({ id }) => id === fileId);
  assert.ok(file, "Original CRAM must remain assigned to the same person");
  assert.equal(file.kind, "CRAM");
  for (const [label, summary] of [
    ["Job result", outcome.summary],
    ["Library", file.coverage],
  ]) {
    assert.ok(summary, `${label}: coverage must exist`);
    assert.equal(summary.job_id, jobId, `${label}: exact job ID`);
    assert.equal(summary.scope, "whole_file", `${label}: whole-file scope`);
    assert.equal(summary.sampled, false, `${label}: measured, not sampled`);
    assert.ok(
      Number.isFinite(summary.mean_depth) && summary.mean_depth > 0 && summary.mean_depth < 0.1,
      `${label}: expected a positive mean depth below 0.1`
    );
  }
  assert.equal(
    file.coverage.mean_depth,
    outcome.summary.mean_depth,
    "Library mean depth must equal the exact job result"
  );
}
