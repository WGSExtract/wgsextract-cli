import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { loadPlanFile, NEXT_ROOT, SHIPPED_PLANS_DIR } from "../scripts/test-plan-schema.mjs";

test("dry-run help and README disclose explicitly requested validation report writes", () => {
  const help = execFileSync(process.execPath, [path.join(NEXT_ROOT, "scripts/run-test-plan.mjs"), "--help"], {
    encoding: "utf8",
  });
  assert.match(help, /--dry-run[^\n]*writes validation reports only with explicit --out/);
  const readme = readFileSync(path.join(NEXT_ROOT, "README.md"), "utf8");
  assert.match(
    readme,
    /No files are\s+written unless `--out` is explicitly supplied; then validation reports are written/
  );
});

test("hg19 coverage is described as partial until it is qualified against the real daemon and CLI", () => {
  const { plan } = loadPlanFile(path.join(SHIPPED_PLANS_DIR, "fresh-install-default-hg19-test-genome.json"));
  assert.match(plan.description, /Partial Classic execution parity/);
  const readme = readFileSync(path.join(NEXT_ROOT, "README.md"), "utf8");
  assert.match(readme, /partial Classic execution parity/);
  assert.match(readme, /Real-server\/CLI qualification remains open in #2205/);
});
