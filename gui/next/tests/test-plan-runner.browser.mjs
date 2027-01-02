import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { promisify } from "node:util";
import { attachMockDesktopBridge } from "../scripts/test-plan-mock.mjs";
import { runAllTestPlans, runTestPlan } from "../scripts/run-test-plan.mjs";
import {
  loadPlanFile,
  NetworkPolicyError,
  NEXT_ROOT,
  REPO_ROOT,
  REPORT_SCHEMA_VERSION,
  SHIPPED_PLANS_DIR,
} from "../scripts/test-plan-schema.mjs";

const execFileAsync = promisify(execFile);
const RUNNER_SCRIPT = path.join(NEXT_ROOT, "scripts", "run-test-plan.mjs");
const TEMP_OUT_BASE = path.join(REPO_ROOT, "out", "next-test-plans");

async function createTempOutDir(t, prefix, keep = false) {
  await mkdir(TEMP_OUT_BASE, { recursive: true });
  const dir = await mkdtemp(path.join(TEMP_OUT_BASE, prefix));
  if (!keep) {
    t.after(async () => {
      await rm(dir, { recursive: true, force: true });
    });
  }
  return dir;
}

test(
  "offline plan completes end-to-end in mock mode without --allow-network and refuses network plans by default",
  { timeout: 60_000 },
  async (t) => {
    const outDir = await createTempOutDir(t, "browser-offline-");
    const offlinePlan = path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json");

    const { report, reportPath } = await runTestPlan({
      planPath: offlinePlan,
      mode: "mock",
      allowNetwork: false,
      outDir,
      signal: t.signal,
    });

    assert.equal(report.schemaVersion, REPORT_SCHEMA_VERSION);
    assert.equal(report.status, "passed");
    assert.equal(report.plan.id, "post-v063-mini-opt-in");
    assert.equal(report.network.required, false);
    assert.equal(report.network.allowed, false);
    assert.equal(report.network.effective, "offline");
    assert.equal(report.network.externalRequestsBlocked, 0);
    assert.equal(report.summary.failed, 0);
    assert.equal(report.summary.passed, report.summary.total);
    assert.ok(reportPath && existsSync(reportPath));

    for (const step of report.steps) {
      assert.equal(step.status, "passed", `Expected step ${step.id} to pass`);
      assert.ok(step.logFile, `Expected per-step log path for ${step.id}`);
      const logPath = path.join(outDir, step.logFile);
      assert.ok(existsSync(logPath), `Expected step log file ${logPath}`);
      const logText = await readFile(logPath, "utf8");
      assert.match(logText, /passed/, `Step log ${step.id} should record completion`);
    }

    // Network-requiring plan must be refused without --allow-network.
    const networkPlan = path.join(SHIPPED_PLANS_DIR, "aadr-2m-opt-in.json");
    await assert.rejects(
      runTestPlan({ planPath: networkPlan, mode: "mock", allowNetwork: false, outDir, signal: t.signal }),
      (error) => error instanceof NetworkPolicyError && error.code === "ERR_NETWORK_NOT_ALLOWED"
    );
  }
);

test(
  "all 4 shipped Classic-migrated plans execute end-to-end in offline mock/fixture mode and emit valid reports + logs",
  { timeout: 120_000 },
  async (t) => {
    const outDir = await createTempOutDir(t, "browser-all-", process.env.WGSE_KEEP_PLAN_REPORTS === "1");

    // The local fake serves the consent flows; mock mode still aborts external requests.
    const { report, reportPath, results } = await runAllTestPlans({
      mode: "mock",
      allowNetwork: true,
      outDir,
      signal: t.signal,
    });

    assert.equal(report.schemaVersion, REPORT_SCHEMA_VERSION);
    assert.equal(report.status, "passed");
    assert.equal(report.plans.length, 4);
    assert.equal(results.length, 4);
    assert.ok(reportPath && existsSync(reportPath));

    const aggregateDisk = JSON.parse(await readFile(reportPath, "utf8"));
    assert.equal(aggregateDisk.status, "passed");
    assert.deepEqual(aggregateDisk.plans.map((entry) => entry.id).sort(), [
      "aadr-2m-opt-in",
      "fresh-install-default-hg19-test-genome",
      "fresh-install-hs38dh-ladan-microarray",
      "post-v063-mini-opt-in",
    ]);

    for (const entry of results) {
      assert.equal(entry.report.status, "passed", `Plan ${entry.report.plan.id} failed`);
      assert.equal(entry.report.summary.failed, 0);
      assert.equal(entry.report.summary.skipped, 0);
      assert.equal(entry.report.summary.passed, entry.report.summary.total);
      assert.equal(entry.report.network.externalRequestsBlocked, 0);
      assert.ok(entry.reportPath && existsSync(entry.reportPath));

      const diskReport = JSON.parse(await readFile(entry.reportPath, "utf8"));
      const planSteps = new Map(
        loadPlanFile(path.join(SHIPPED_PLANS_DIR, `${entry.report.plan.id}.json`)).plan.steps.map((step) => [
          step.id,
          step,
        ])
      );
      assert.equal(diskReport.schemaVersion, REPORT_SCHEMA_VERSION);
      assert.equal(diskReport.plan.id, entry.report.plan.id);
      assert.equal(diskReport.status, "passed");

      for (const step of diskReport.steps) {
        assert.equal(step.status, "passed", `Step ${entry.report.plan.id}/${step.id} did not pass`);
        assert.ok(step.durationMs >= 0);
        assert.ok(step.logFile);
        const absLog = path.join(diskReport.outDir, step.logFile);
        assert.ok(existsSync(absLog), `Missing step log ${absLog}`);
        const content = await readFile(absLog, "utf8");
        assert.ok(content.trim().length > 0, `Empty step log ${absLog}`);
        const planStep = planSteps.get(step.id);
        assert.ok(planStep, `Plan step ${step.id} exists`);
        const declaredParams = Object.keys(planStep.params).length;
        // Every declared request expectation, check-only estimate and submission was verified.
        for (const action of planStep.actions) {
          if (action.request) {
            assert.ok(
              content.includes(
                `Verified 1 POST ${action.request.path} request(s) match all ${Object.keys(action.request.body).length} expected fields`
              ),
              `Expected verified ${action.request.path} request in ${entry.report.plan.id}/${step.id}`
            );
          } else if (action.type === "check-inputs" && declaredParams > 0) {
            assert.ok(
              content.includes(
                `Verified check inputs request for ${step.op} matches all ${declaredParams} declared params`
              ),
              `Expected verified check inputs request in ${entry.report.plan.id}/${step.id}`
            );
          } else if (action.type === "submit-task" && declaredParams > 0) {
            assert.ok(
              content.includes(
                `Verified submitted payload for ${step.op} matches all ${declaredParams} declared params`
              ),
              `Expected verified submitted payload in ${entry.report.plan.id}/${step.id}`
            );
          }
        }
        if (step.op === "microarray/make") {
          assert.match(
            content,
            /Verified submitted payload for microarray\/make matches all \d+ declared params/,
            `Expected verified payload check in ${entry.report.plan.id}/${step.id}`
          );
          assert.ok(
            step.observedOps.some((item) => item.op === "microarray/make" && item.status === "succeeded"),
            `Expected terminal succeeded status for microarray/make in ${entry.report.plan.id}/${step.id}`
          );
        }
      }
    }
  }
);

test("CLI entrypoint enforces offline-by-default and succeeds on --dry-run", { timeout: 30_000 }, async () => {
  const offlinePlan = path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json");
  const { stdout } = await execFileAsync(process.execPath, [RUNNER_SCRIPT, "--dry-run", "--plan", offlinePlan], {
    cwd: NEXT_ROOT,
  });
  const parsed = JSON.parse(stdout);
  assert.equal(parsed.status, "passed");
  assert.equal(parsed.dryRun, true);
  assert.equal(parsed.plan.id, "post-v063-mini-opt-in");

  const networkPlan = path.join(SHIPPED_PLANS_DIR, "aadr-2m-opt-in.json");
  await assert.rejects(
    execFileAsync(process.execPath, [RUNNER_SCRIPT, "--dry-run", "--plan", networkPlan], { cwd: NEXT_ROOT }),
    (error) => error.code === 1 && /ERR_NETWORK_NOT_ALLOWED/.test(String(error.stderr))
  );
});

test("Jobs verification rejects an empty list after successful API operations", { timeout: 90_000 }, async (t) => {
  const outDir = await createTempOutDir(t, "browser-empty-jobs-");
  const planPath = path.join(outDir, "empty-jobs.json");
  const plan = JSON.parse(await readFile(path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json"), "utf8"));
  plan.steps.at(-1).timeoutMs = 1000;
  await writeFile(planPath, JSON.stringify(plan));
  const { report } = await runTestPlan({
    planPath,
    allowedRoot: outDir,
    outDir,
    signal: t.signal,
    _deps: {
      async attachObserver(page, { baseUrl, log }) {
        const observer = await attachMockDesktopBridge(page, {
          baseUrl,
          allowNetwork: false,
          workspace: "/fixture",
          log,
        });
        for (const endpoint of ["/api/next/jobs", "/api/next/jobs?*", "/v1/jobs", "/v1/jobs?*"]) {
          await page.route(`${baseUrl}${endpoint}`, (route) => route.fulfill({ json: { jobs: [] } }));
        }
        return observer;
      },
    },
  });
  assert.equal(report.status, "failed");
  const verification = report.steps.at(-1);
  assert.equal(verification.id, "jobs-verify");
  assert.equal(verification.status, "failed");
  assert.match(verification.error.message, /data-job-id/);
  for (const step of report.steps.slice(0, -1)) {
    assert.equal(step.status, "passed", `${step.id} must complete before the negative Jobs assertion`);
  }
  const multiqc = report.steps.find((step) => step.id === "offline-multiqc-explicit-replace");
  assert.ok(multiqc.observedOps.some(({ op, status }) => op === "qc/multiqc" && status === "succeeded"));
});

test(
  "submit-only generic browser fixture fills declared params and reaches terminal success",
  { timeout: 60_000 },
  async (t) => {
    const outDir = await createTempOutDir(t, "browser-submit-only-");
    const original = JSON.parse(await readFile(path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json"), "utf8"));
    const step = original.steps[0];
    step.actions = [{ type: "submit-task" }];
    const planPath = path.join(outDir, "submit-only.json");
    await writeFile(planPath, JSON.stringify({ ...original, id: "submit-only-generic", steps: [step] }));
    const { report } = await runTestPlan({ planPath, allowedRoot: outDir, outDir, signal: t.signal });
    assert.equal(report.status, "passed", JSON.stringify(report.error ?? report.steps[0]?.error));
    assert.deepEqual(report.steps[0].observedOps, [{ op: "qc/coverage", status: "succeeded" }]);
    const log = await readFile(path.join(outDir, report.steps[0].logFile), "utf8");
    for (const key of Object.keys(step.params)) assert.ok(log.includes(`Param #tool-field-${key} = `));
    assert.ok(log.includes("Verified submitted payload for qc/coverage matches all 3 declared params"));
  }
);

test(
  "hg19 download step rejects stale Small test genome inventory after job success",
  { timeout: 60_000 },
  async (t) => {
    const outDir = await createTempOutDir(t, "browser-stale-test-genome-");
    const plan = JSON.parse(
      await readFile(path.join(SHIPPED_PLANS_DIR, "fresh-install-default-hg19-test-genome.json"), "utf8")
    );
    plan.steps = plan.steps.slice(0, 2);
    plan.steps[1].timeoutMs = 10_000;
    const planPath = path.join(outDir, "stale-test-genome.json");
    await writeFile(planPath, JSON.stringify(plan));
    let inventoryReads = 0;
    const { report } = await runTestPlan({
      planPath,
      allowedRoot: outDir,
      outDir,
      mode: "mock",
      allowNetwork: true,
      signal: t.signal,
      _deps: {
        async attachObserver(page, { baseUrl, log }) {
          const observer = await attachMockDesktopBridge(page, {
            baseUrl,
            allowNetwork: true,
            workspace: "/fixture",
            log,
          });
          await page.route(`${baseUrl}/api/next/references/examples`, (route) => {
            inventoryReads += 1;
            return route.fulfill({
              json: {
                testGenome: { status: "missing", path: "/fixture/mygenomes/wgsextract-benchmark-hg19-mini" },
                downloadsAvailable: true,
                examples: [],
              },
            });
          });
          return observer;
        },
      },
    });
    const download = report.steps[1];
    assert.ok(download.observedOps.some(({ op, status }) => op === "library/examples/get" && status === "succeeded"));
    assert.equal(report.status, "failed");
    assert.equal(report.steps[0].status, "passed");
    assert.equal(download.status, "failed");
    assert.match(download.error.message, /Installed/);
    assert.ok(inventoryReads >= 2, `Expected completion-triggered inventory refresh, got ${inventoryReads} reads`);
    assert.equal(report.network.externalRequestsBlocked, 0);
  }
);

test("final route assertion rejects a redirected Jobs URL with matching content", { timeout: 60_000 }, async (t) => {
  const outDir = await createTempOutDir(t, "browser-wrong-destination-");
  const original = JSON.parse(await readFile(path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json"), "utf8"));
  const jobsStep = original.steps.at(-1);
  const planPath = path.join(outDir, "wrong-destination.json");
  await writeFile(
    planPath,
    JSON.stringify({
      ...original,
      steps: [
        {
          ...jobsStep,
          dependsOn: [],
          // Keep shipped assertion order; this isolated step has no submitted jobs.
          assertions: jobsStep.assertions.filter((assertion) => assertion.type !== "job-result"),
          timeoutMs: 10_000,
        },
      ],
    })
  );
  const { report } = await runTestPlan({
    planPath,
    allowedRoot: outDir,
    outDir,
    signal: t.signal,
    _deps: {
      async attachObserver(page, { baseUrl, log }) {
        const observer = await attachMockDesktopBridge(page, {
          baseUrl,
          allowNetwork: false,
          workspace: "/fixture",
          log,
        });
        await page.route(`${baseUrl}/next/jobs`, (route) =>
          route.fulfill({ status: 302, headers: { location: "/next/jobs?unexpected=1" } })
        );
        return observer;
      },
    },
  });
  assert.equal(report.status, "failed");
  assert.match(report.steps[0].error.message, /URL assertion failed/);
  const log = await readFile(path.join(outDir, report.steps[0].logFile), "utf8");
  assert.match(log, /Assert heading: "Jobs"/);
});

test(
  "final route assertion catches a client-side redirect during the job-success wait",
  { timeout: 60_000 },
  async (t) => {
    const outDir = await createTempOutDir(t, "browser-late-redirect-");
    const original = JSON.parse(
      await readFile(path.join(SHIPPED_PLANS_DIR, "fresh-install-default-hg19-test-genome.json"), "utf8")
    );
    const sourceStep = original.steps.find((step) => step.id === "coverage-sample");
    const step = { ...sourceStep, dependsOn: [], params: {}, presetParams: [], actions: [], timeoutMs: 10_000 };
    const planPath = path.join(outDir, "late-redirect.json");
    await writeFile(planPath, JSON.stringify({ ...original, requiresNetwork: false, steps: [step] }));
    let redirected = false;
    const { report } = await runTestPlan({
      planPath,
      allowedRoot: outDir,
      outDir,
      signal: t.signal,
      _deps: {
        async attachObserver(page, { baseUrl, log }) {
          const observer = await attachMockDesktopBridge(page, {
            baseUrl,
            allowNetwork: false,
            workspace: "/fixture",
            log,
          });
          // Isolate assertion sequencing from app behavior: main is visible immediately,
          // but the synthetic operation completes only when the runner polls it.
          await page.route(`${baseUrl}${step.route}`, (route) =>
            route.fulfill({
              contentType: "text/html",
              body: "<!doctype html><main>Waiting for the synthetic operation</main>",
            })
          );
          const observedOps = new Map();
          return {
            ...observer,
            getObservedOps: () => observedOps,
            async pollOpStatus(op) {
              assert.equal(op, step.op);
              assert.equal(page.url(), `${baseUrl}${step.route}`);
              await page.evaluate(() => {
                globalThis.history.replaceState(null, "", `${globalThis.location.pathname}?tool=unexpected`);
              });
              redirected = true;
              observedOps.set(op, "succeeded");
            },
          };
        },
      },
    });
    assert.equal(redirected, true, "the client-side redirect must occur while waiting for job success");
    assert.equal(report.status, "failed");
    assert.match(report.steps[0].error.message, /URL assertion failed/);
    assert.ok(report.steps[0].observedOps.some(({ op, status }) => op === step.op && status === "succeeded"));
    const log = await readFile(path.join(outDir, report.steps[0].logFile), "utf8");
    assert.match(log, /Assert api-op: qc\/coverage \(succeeded\)/);
  }
);
