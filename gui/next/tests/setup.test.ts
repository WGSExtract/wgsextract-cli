import assert from "node:assert/strict";
import test from "node:test";
import { dependencyLocation, dependencyTarget } from "../src/settings/dependency-route.ts";
import { appendLog } from "../src/settings/setup-run.ts";

test("#2009: dependency setup round-trips the operation and rejects unsafe return links", () => {
  const from = "tools/basecall?op=basecall&file=fixture";
  const action = dependencyTarget(
    { code: "tool_missing", severity: "error", tool: "dorado", environment: "jartools", message: "" },
    from
  );
  assert.ok(action);
  assert.deepEqual(dependencyLocation(action.href.slice(1)), { tool: "dorado", from });
  assert.deepEqual(dependencyLocation("setup?tool=dorado&from=https%3A%2F%2Fexample.org"), {
    tool: "dorado",
    from: undefined,
  });
  assert.equal(dependencyLocation("setup?tool=--help"), undefined);
});

test("#2009: noisy installation output retains the recent tail for viewing and copying", () => {
  const log = appendLog(`first output\n${"x".repeat(100_000)}`, "\nInstall complete.");
  assert.doesNotMatch(log, /first output/);
  assert.match(log, /Install complete\.$/);
  assert.ok(log.length < 100_000);
});
