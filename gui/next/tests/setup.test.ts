import assert from "node:assert/strict";
import test from "node:test";
import { dependencyLocation, dependencyTarget } from "../src/settings/dependency-route.ts";
import { appendLog } from "../src/settings/setup-run.ts";

test("#2009: dependency links open Installed programs and preserve the task", () => {
  const from = "task/long-reads/alice-123456?op=reads%2Fbasecall";
  const action = dependencyTarget(
    { code: "tool_missing", severity: "error", tool: "dorado", environment: "jartools", message: "" },
    from
  );
  assert.ok(action);
  assert.match(action.href, /^\/next\/programs\?tool=dorado&from=/);
  assert.deepEqual(dependencyLocation(action.href.slice("/next/".length)), { tool: "dorado", from });
  assert.deepEqual(dependencyLocation(`setup?tool=dorado&from=${encodeURIComponent(from)}`), { tool: "dorado", from });
});

test("#2009: dependency links reject unsafe tool names and external return routes", () => {
  for (const route of ["programs", "setup"]) {
    assert.deepEqual(dependencyLocation(`${route}?tool=dorado&from=https%3A%2F%2Fexample.org`), {
      tool: "dorado",
      from: undefined,
    });
    assert.equal(dependencyLocation(`${route}?tool=--help`), undefined);
  }
  const diagnostic = { code: "tool_missing", severity: "error", tool: "../bad", message: "" } as const;
  assert.equal(dependencyTarget(diagnostic, "task/long-reads"), undefined);
  assert.equal(dependencyTarget({ ...diagnostic, tool: "dorado" }, "//example.org"), undefined);
  assert.equal(dependencyTarget({ ...diagnostic, tool: "dorado" }, "programs"), undefined);
});

test("#2009: noisy installation output retains the recent tail for viewing and copying", () => {
  const log = appendLog(`first output\n${"x".repeat(100_000)}`, "\nInstall complete.");
  assert.doesNotMatch(log, /first output/);
  assert.match(log, /Install complete\.$/);
  assert.ok(log.length < 100_000);
});
