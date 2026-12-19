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

test("hg19 coverage is described as partial and navigation-only steps remain distinguishable from executed jobs", () => {
  const { plan } = loadPlanFile(path.join(SHIPPED_PLANS_DIR, "fresh-install-default-hg19-test-genome.json"));
  assert.match(plan.description, /Partial Classic execution parity/);
  const readme = readFileSync(path.join(NEXT_ROOT, "README.md"), "utf8");
  assert.match(readme, /partial Classic execution parity/);
  assert.match(readme, /missing submissions, separate coverage modes and terminal checks remain in\s+#2205/);
  for (const id of ["convert-bam-cram", "align-fastq", "trio-analysis", "mt-haplogroup", "unindex-alignment"]) {
    const step = plan.steps.find((candidate) => candidate.id === id);
    assert.ok(step, id);
    assert.deepEqual(step.actions, [], `${id} is not executed`);
    assert.ok(step.assertions.every((item) => item.type !== "api-op" || item.status === "ok"));
  }
  assert.ok(
    plan.steps.some(
      (step) =>
        step.actions.some((action) => action.type === "submit-task") &&
        step.assertions.some((item) => item.type === "api-op" && item.status === "succeeded")
    )
  );
});
