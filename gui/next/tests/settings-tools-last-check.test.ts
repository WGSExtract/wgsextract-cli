import assert from "node:assert/strict";
import test from "node:test";
import { isLastToolsCheck } from "../src/settings/api.ts";

test("#2912: last programs check accepts known statuses, RFC 3339 times and tool arrays", () => {
  for (const status of ["runtime_unavailable", "check_rejected", "check_failed", "check_timed_out"]) {
    assert.equal(isLastToolsCheck({ status, checkedAt: "2026-06-01T12:30:00Z" }), true);
  }
  assert.equal(isLastToolsCheck({ status: "ok", checkedAt: "2026-06-01T12:30:00.123+01:00", tools: [] }), true);
  assert.equal(
    isLastToolsCheck({
      status: "ok",
      checkedAt: "2026-06-01T12:30:00Z",
      tools: [{ name: "samtools", group: "mandatory", status: "installed" }],
    }),
    true
  );
});

test("#2912: last programs check rejects malformed records before rendering", () => {
  for (const record of [
    null,
    {},
    { status: "unknown", checkedAt: "2026-06-01T12:30:00Z" },
    { status: "check_failed", checkedAt: "yesterday" },
    { status: "check_failed", checkedAt: "2026-06-01" },
    { status: "check_failed", checkedAt: "2026-13-01T12:30:00Z" },
    { status: "check_failed" },
    { status: "ok", checkedAt: "2026-06-01T12:30:00Z" },
    { status: "ok", checkedAt: "2026-06-01T12:30:00Z", tools: null },
    { status: "ok", checkedAt: "2026-06-01T12:30:00Z", tools: {} },
    { status: "ok", checkedAt: "2026-06-01T12:30:00Z", tools: [null] },
  ])
    assert.equal(isLastToolsCheck(record), false, JSON.stringify(record));
});
