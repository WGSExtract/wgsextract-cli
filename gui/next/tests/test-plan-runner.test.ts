import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { EventEmitter } from "node:events";
import { existsSync, readFileSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, symlink, writeFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { promisify } from "node:util";
import {
  parseRunnerArgs,
  runAllTestPlans,
  runTestPlan,
  startRealServer,
  waitForChildStartup,
  type PlanReport,
} from "../scripts/run-test-plan.mjs";
import {
  assertApiOpStatus,
  assertSubmittedPayloadMatches,
  attachMockDesktopBridge,
  attachRealApiObserver,
  executeBrowserStep,
  normalizeMicroarrayFormats,
} from "../scripts/test-plan-mock.mjs";
import {
  assertNetworkPolicy,
  assertSafeInternalRoute,
  assertSafePathValue,
  listShippedPlanPaths,
  loadPlanFile,
  NetworkPolicyError,
  parseOverrideKey,
  PLAN_SCHEMA_VERSION,
  PlanValidationError,
  REPO_ROOT,
  REPORT_SCHEMA_VERSION,
  resolveOutputDir,
  resolvePlanInputs,
  resolvePlanPath,
  selectPlanOverrides,
  SHIPPED_PLANS_DIR,
  validatePlan,
  type ValidatedPlanStep,
} from "../scripts/test-plan-schema.mjs";

const EXPECTED_SHIPPED_IDS = [
  "aadr-2m-opt-in",
  "fresh-install-default-hg19-test-genome",
  "fresh-install-hs38dh-ladan-microarray",
  "post-v063-mini-opt-in",
];

function minimalValidPlan(overrides: Record<string, unknown> = {}) {
  return {
    schemaVersion: PLAN_SCHEMA_VERSION,
    id: "minimal-offline",
    title: "Minimal offline scenario",
    steps: [
      {
        id: "open-jobs",
        kind: "navigate",
        route: "/next/jobs",
        assertions: [{ type: "heading", name: "Jobs" }],
      },
    ],
    ...overrides,
  };
}

test("all 4 shipped scenario plans validate against the declarative schema and use #2181 ops", () => {
  const planPaths = listShippedPlanPaths(SHIPPED_PLANS_DIR);
  assert.equal(planPaths.length, 4);

  const loaded = planPaths.map((planPath) => loadPlanFile(planPath, { allowedRoot: SHIPPED_PLANS_DIR }));
  const ids = loaded.map(({ plan }) => plan.id).sort();
  assert.deepEqual(ids, EXPECTED_SHIPPED_IDS);

  for (const { plan } of loaded) {
    for (const step of plan.steps) {
      assert.ok(
        step.assertions.some(
          (assertion) => assertion.type === "url" && assertion.pattern === step.route && assertion.exact === true
        ),
        `${plan.id}/${step.id} must assert its exact destination including task selectors`
      );
    }
  }

  const byId = new Map(loaded.map(({ plan }) => [plan.id, plan]));

  // Offline baseline plan stays offline by default.
  const offlinePlan = byId.get("post-v063-mini-opt-in");
  assert.ok(offlinePlan);
  assert.equal(offlinePlan.requiresNetwork, false);
  assert.deepEqual(offlinePlan.networkSteps, []);
  const offlineOps = new Set(offlinePlan.steps.map((step) => step.op).filter(Boolean));
  for (const op of ["qc/coverage", "reads/extract", "qc/fastqc", "qc/multiqc"]) {
    assert.ok(offlineOps.has(op), `post-v063-mini-opt-in must cover ${op}`);
  }

  // Network plans declare requiresNetwork: true and explicit download consent steps.
  const hg19Plan = byId.get("fresh-install-default-hg19-test-genome");
  assert.ok(hg19Plan);
  assert.equal(hg19Plan.requiresNetwork, true);
  const hg19Ops = new Set(hg19Plan.steps.map((step) => step.op).filter(Boolean));
  for (const op of ["library/examples/get", "ref/get", "ref/check", "inspect", "qc/coverage", "microarray/make"]) {
    assert.ok(hg19Ops.has(op), `fresh-install-default-hg19-test-genome must cover ${op}`);
  }

  const hs38Plan = byId.get("fresh-install-hs38dh-ladan-microarray");
  assert.ok(hs38Plan);
  assert.equal(hs38Plan.requiresNetwork, true);
  assert.ok(hs38Plan.steps.some((step) => step.op === "ref/get"));
  assert.ok(hs38Plan.steps.some((step) => step.op === "microarray/make"));

  const aadrPlan = byId.get("aadr-2m-opt-in");
  assert.ok(aadrPlan);
  assert.equal(aadrPlan.requiresNetwork, true);
  const install = aadrPlan.steps.find((step) => step.id === "aadr-2m-install");
  assert.equal(install?.op, "data/get");
  assert.deepEqual(install?.actions.find((action) => action.type === "review-consent")?.request?.body, {
    kind: "resource",
    id: "microarray-targets",
  });
  assert.ok(aadrPlan.steps.some((step) => step.op === "microarray/make"));
});

/** Resolves the `{{workspace}}`, `{{outDir}}` and `{{input.*}}` templates a shipped plan's task step submits. */
function shippedTaskParams(planId: string, stepId: string): Record<string, unknown> {
  const { plan } = loadPlanFile(path.join(SHIPPED_PLANS_DIR, `${planId}.json`), { allowedRoot: SHIPPED_PLANS_DIR });
  const step = plan.steps.find((item) => item.id === stepId);
  assert.ok(step?.params, `${planId} must declare params for ${stepId}`);
  const { values } = resolvePlanInputs(plan, {}, { workspace: "/workspace", outDir: "/workspace/out" });
  return Object.fromEntries(
    Object.entries(step.params).map(([key, value]) => [
      key,
      typeof value === "string"
        ? value.replace(/\{\{input\.([\w.-]+)\}\}/g, (_match, name: string) => values[name] ?? "")
        : value,
    ])
  );
}

test("the offline plan's MultiQC steps scan the folder its FastQC step writes to", () => {
  const fastqcOut = shippedTaskParams("post-v063-mini-opt-in", "fastqc-for-aggregation").outdir;
  // Without an output folder the CLI writes beside the FASTQ, where MultiQC does not look.
  assert.equal(typeof fastqcOut, "string");
  for (const stepId of ["offline-multiqc", "offline-multiqc-explicit-replace"]) {
    const scanned = String(shippedTaskParams("post-v063-mini-opt-in", stepId).input);
    const relative = path.posix.relative(scanned, String(fastqcOut));
    assert.ok(!relative.startsWith(".."), `${stepId} scans ${scanned}, but FastQC writes to ${String(fastqcOut)}`);
  }
});

test("the hg19 plan calls variants where the mini reference has a known ploidy", () => {
  // The rebased mini reference has no confirmed build, so whole-reference calling refuses to choose a ploidy.
  const planId = "fresh-install-default-hg19-test-genome";
  const all = shippedTaskParams(planId, "call-variants");
  assert.deepEqual([all.region, all.ploidy], ["20", "2"]);
  assert.equal(shippedTaskParams(planId, "call-small-gatk").region, "20");
});

test("requiresNetwork defaults to false when omitted and promotes to true if any step requires network", () => {
  const defaultPlan = validatePlan(minimalValidPlan());
  assert.equal(defaultPlan.requiresNetwork, false);
  assert.deepEqual(defaultPlan.networkSteps, []);

  const stepNetPlan = validatePlan(
    minimalValidPlan({
      steps: [
        {
          id: "download-ref",
          kind: "reference-action",
          route: "/next/references/genomes?genome=hg19",
          op: "ref/get",
          requiresNetwork: true,
        },
      ],
    })
  );
  assert.equal(stepNetPlan.requiresNetwork, true);
  assert.deepEqual(stepNetPlan.networkSteps, ["download-ref"]);
});

test("offline-by-default refuses requiresNetwork plans unless --allow-network is passed", async () => {
  const aadrPath = path.join(SHIPPED_PLANS_DIR, "aadr-2m-opt-in.json");
  const { plan } = loadPlanFile(aadrPath);

  assert.throws(
    () => assertNetworkPolicy(plan, { allowNetwork: false }),
    (error: unknown) =>
      error instanceof NetworkPolicyError &&
      error.code === "ERR_NETWORK_NOT_ALLOWED" &&
      error.planId === "aadr-2m-opt-in" &&
      error.message.includes("--allow-network")
  );
  assert.doesNotThrow(() => assertNetworkPolicy(plan, { allowNetwork: true }));

  await assert.rejects(
    runTestPlan({ planPath: aadrPath, dryRun: true, allowNetwork: false }),
    (error: unknown) => error instanceof NetworkPolicyError && error.code === "ERR_NETWORK_NOT_ALLOWED"
  );

  await assert.rejects(
    runAllTestPlans({ dryRun: true, allowNetwork: false }),
    (error: unknown) => error instanceof NetworkPolicyError && error.code === "ERR_NETWORK_NOT_ALLOWED"
  );
});

test("--dry-run resolves step graph and writes report.json only when outDir is explicitly provided", async (t) => {
  const offlinePath = path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json");

  // Without outDir: zero filesystem mutation, valid structured report returned.
  const pureDry = await runTestPlan({ planPath: offlinePath, dryRun: true, allowNetwork: false });
  assert.equal(pureDry.reportPath, null);
  assert.equal(pureDry.report.schemaVersion, REPORT_SCHEMA_VERSION);
  assert.equal(pureDry.report.dryRun, true);
  assert.equal(pureDry.report.status, "passed");
  assert.equal(pureDry.report.network.effective, "offline");
  assert.equal(pureDry.report.summary.planned, pureDry.report.steps.length);
  assert.ok(pureDry.report.steps.every((step) => step.status === "planned" && step.logFile === null));

  // With outDir under out/: writes report.json cleanly.
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await import("node:fs/promises").then(({ mkdir }) => mkdir(outRoot, { recursive: true }));
  const tempDir = await mkdtemp(path.join(outRoot, "unit-dry-run-"));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
  });

  const written = await runAllTestPlans({
    dryRun: true,
    allowNetwork: true,
    outDir: tempDir,
  });
  assert.equal(written.report.status, "passed");
  assert.equal(written.report.plans.length, 4);
  assert.ok(written.reportPath && existsSync(written.reportPath));

  const parsedAggregate = JSON.parse(await readFile(written.reportPath, "utf8")) as {
    schemaVersion: number;
    plans: Array<{ id: string; reportPath: string }>;
  };
  assert.equal(parsedAggregate.schemaVersion, REPORT_SCHEMA_VERSION);
  assert.equal(parsedAggregate.plans.length, 4);
  for (const item of parsedAggregate.plans) {
    assert.ok(existsSync(item.reportPath), `Expected per-plan dry-run report at ${item.reportPath}`);
    const stepDir = path.join(path.dirname(item.reportPath), "steps");
    assert.equal(existsSync(stepDir), false, "--dry-run must not create execution step logs");
  }
});

test("path traversal and output confinement strictly reject paths outside REPO_ROOT/out (normal and --dry-run)", async (t) => {
  for (const unsafe of ["../etc/passwd", "foo/../../bar", "dir/%2e%2e/secret", "bad\0path", "https://evil.example/x"]) {
    assert.throws(() => assertSafePathValue(unsafe, "testField"), PlanValidationError);
  }
  for (const unsafeRoute of [
    "/next/../secret",
    "/next/%2e%2e/x",
    "https://evil.example/next",
    "/api/next/tools",
    "/next//jobs",
  ]) {
    assert.throws(() => assertSafeInternalRoute(unsafeRoute, "step"), PlanValidationError);
  }

  assert.throws(
    () => resolvePlanPath("../../outside.json", { cwd: SHIPPED_PLANS_DIR, allowedRoot: SHIPPED_PLANS_DIR }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_PATH_TRAVERSAL"
  );
  assert.throws(() => resolvePlanPath("not-json.txt", { cwd: SHIPPED_PLANS_DIR }), PlanValidationError);

  const outsidePaths = [
    path.join(REPO_ROOT, "tmp", "wgse-escape-out"),
    path.resolve(REPO_ROOT, "..", "outside-repo"),
    REPO_ROOT,
    path.join(REPO_ROOT, "policy"),
    path.join(REPO_ROOT, "src/wgsextract_cli"),
    path.join(REPO_ROOT, "gui/next"),
    path.join(REPO_ROOT, "out-sibling"),
  ];
  for (const forbiddenOut of outsidePaths) {
    assert.throws(
      () => resolveOutputDir(forbiddenOut, { repoRoot: REPO_ROOT }),
      (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR",
      `Expected resolveOutputDir to reject ${forbiddenOut}`
    );
  }
  assert.throws(
    () => resolveOutputDir("out/../../escape", { cwd: REPO_ROOT, repoRoot: REPO_ROOT }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_PATH_TRAVERSAL"
  );

  // Positive containment allows valid subdirectories inside REPO_ROOT/out.
  const validNested = resolveOutputDir("out/next-test-plans/nested/nonexistent-dir", {
    cwd: REPO_ROOT,
    repoRoot: REPO_ROOT,
  });
  assert.ok(validNested.startsWith(path.join(REPO_ROOT, "out") + path.sep));

  // Symlink escapes target repository tmp/, which is outside out/ regardless of TMPDIR.
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await mkdir(outRoot, { recursive: true });
  const tempDir = await mkdtemp(path.join(outRoot, "unit-symlink-out-"));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
  });
  const symlinkToTmp = path.join(tempDir, "escape-link");
  const danglingSymlink = path.join(tempDir, "dangling-escape");
  await mkdir(path.join(REPO_ROOT, "tmp"), { recursive: true });
  const outsideDir = await mkdtemp(path.join(REPO_ROOT, "tmp", "plan-confinement-"));
  t.after(() => rm(outsideDir, { recursive: true, force: true }));
  await symlink(outsideDir, symlinkToTmp);
  await symlink(path.join(outsideDir, "does-not-exist"), danglingSymlink);

  for (const escapeCandidate of [symlinkToTmp, path.join(symlinkToTmp, "sub"), path.join(danglingSymlink, "sub")]) {
    assert.throws(
      () => resolveOutputDir(escapeCandidate, { repoRoot: REPO_ROOT }),
      (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR",
      `Expected symlink escape ${escapeCandidate} to be rejected`
    );
  }

  // Both normal runs and --dry-run must reject --out outside REPO_ROOT/out.
  const offlinePath = path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json");
  const tmpEscape = path.join(REPO_ROOT, "tmp", "wgse-plan-out-denied");
  await assert.rejects(
    runTestPlan({ planPath: offlinePath, dryRun: true, outDir: tmpEscape }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  await assert.rejects(
    runTestPlan({ planPath: offlinePath, dryRun: false, outDir: tmpEscape }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  await assert.rejects(
    runAllTestPlans({ dryRun: true, allowNetwork: true, outDir: tmpEscape }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
});

test("schema validation rejects unknown step kinds, invalid actions/assertions, cycles, and unknown overrides", () => {
  assert.throws(
    () =>
      validatePlan(
        minimalValidPlan({
          steps: [{ id: "bad", kind: "shell-exec", route: "/next/jobs" }],
        })
      ),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNKNOWN_STEP_KIND"
  );

  assert.throws(
    () =>
      validatePlan(
        minimalValidPlan({
          steps: [{ id: "bad-act", kind: "navigate", route: "/next/jobs", actions: [{ type: "eval-js" }] }],
        })
      ),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNKNOWN_ACTION"
  );

  assert.throws(
    () =>
      validatePlan(
        minimalValidPlan({
          steps: [{ id: "bad-assert", kind: "navigate", route: "/next/jobs", assertions: [{ type: "arbitrary" }] }],
        })
      ),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNKNOWN_ASSERTION"
  );

  assert.throws(
    () =>
      validatePlan(
        minimalValidPlan({
          steps: [
            { id: "step-a", kind: "navigate", route: "/next/jobs", dependsOn: ["step-b"] },
            { id: "step-b", kind: "navigate", route: "/next/tasks", dependsOn: ["step-a"] },
          ],
        })
      ),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_CYCLIC_DEPENDENCY"
  );

  assert.throws(
    () =>
      validatePlan(
        minimalValidPlan({
          steps: [{ id: "step-a", kind: "navigate", route: "/next/jobs", dependsOn: ["missing-step"] }],
        })
      ),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNKNOWN_DEPENDENCY"
  );

  const aadr = loadPlanFile(path.join(SHIPPED_PLANS_DIR, "aadr-2m-opt-in.json")).plan;
  assert.throws(
    () => resolvePlanInputs(aadr, { undeclared_key: "value" }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_INVALID_OVERRIDE"
  );
  assert.throws(
    () => resolvePlanInputs(aadr, { bam_path: "../escape.bam" }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_PATH_TRAVERSAL"
  );
  assert.throws(
    () => resolvePlanInputs(aadr, {}, { mode: "real" }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_MISSING_OVERRIDE"
  );
  const resolvedReal = resolvePlanInputs(
    aadr,
    { bam_path: "/data/sample.bam", ref_fasta: "/data/hg19.fa.gz" },
    { mode: "real" }
  );
  assert.equal(resolvedReal.values.bam_path, "/data/sample.bam");
  assert.equal(resolvedReal.values.ref_fasta, "/data/hg19.fa.gz");
});

test("CLI argument parsing and invalid JSON file handling produce clear structured errors", async (t) => {
  assert.throws(() => parseRunnerArgs([]), PlanValidationError);
  assert.throws(() => parseRunnerArgs(["--plan", "a.json", "--all"]), PlanValidationError);
  assert.throws(() => parseRunnerArgs(["--all", "--mock", "--real"]), PlanValidationError);
  assert.throws(() => parseRunnerArgs(["--all", "--mock", "--url", "http://127.0.0.1:8787"]), PlanValidationError);
  assert.throws(() => parseRunnerArgs(["--all", "--override", "missing_equals"]), PlanValidationError);

  const parsed = parseRunnerArgs([
    "--plan",
    "test-plans/post-v063-mini-opt-in.json",
    "--dry-run",
    "--override",
    "bam_path=/data/test.bam",
  ]);
  assert.equal(parsed.help, false);
  assert.equal(parsed.mode, "mock");
  assert.equal(parsed.dryRun, true);
  assert.equal(parsed.allowNetwork, false);
  assert.deepEqual(parsed.overrides, { bam_path: "/data/test.bam" });

  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await import("node:fs/promises").then(({ mkdir }) => mkdir(outRoot, { recursive: true }));
  const tempDir = await mkdtemp(path.join(outRoot, "unit-bad-json-"));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
  });
  const badJsonPath = path.join(tempDir, "broken.json");
  await writeFile(badJsonPath, "{ not valid json", "utf8");
  assert.throws(
    () => loadPlanFile(badJsonPath),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_PLAN_JSON"
  );
  assert.throws(
    () => loadPlanFile(path.join(tempDir, "does-not-exist.json")),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_PLAN_READ"
  );
});

test(
  "#2205: Windows drive paths preserve spaced overrides and the chosen dry-run report destination",
  {
    skip:
      process.platform !== "win32" || !/^[A-Za-z]:\\/.test(REPO_ROOT)
        ? "requires a Windows drive-letter checkout (UNC paths are not covered)"
        : false,
  },
  async (t) => {
    const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
    await mkdir(outRoot, { recursive: true });
    const fixture = await mkdtemp(path.join(outRoot, "Windows drive paths "));
    t.after(() => rm(fixture, { recursive: true, force: true }));
    const originals = path.join(fixture, "lab originals");
    await mkdir(originals);
    const input = path.join(originals, "synthetic reads.bam");
    const contents = "synthetic input, not a BAM\n";
    await writeFile(input, contents);
    const planPath = path.join(fixture, "offline scenario.json");
    await writeFile(
      planPath,
      JSON.stringify(
        minimalValidPlan({
          inputs: { values: { bam_path: "{{workspace}}/fallback.bam", out_dir: "{{workspace}}/output" } },
          overrides: { allowed: ["bam_path", "out_dir"] },
        })
      )
    );
    const reports = path.join(fixture, "chosen reports");
    const taskOutput = path.join(fixture, "chosen task results");
    assert.match(input, /^[A-Za-z]:\\/);
    const { stdout } = await promisify(execFile)(
      process.execPath,
      [
        path.join(REPO_ROOT, "gui", "next", "scripts", "run-test-plan.mjs"),
        "--dry-run",
        "--plan",
        planPath,
        "--out",
        reports,
        "--override",
        `bam_path=${input}`,
        "--override",
        `minimal-offline:out_dir=${taskOutput}`,
      ],
      { timeout: 30_000 }
    );
    const report = JSON.parse(stdout) as PlanReport;
    assert.equal(report.status, "passed");
    assert.equal(report.dryRun, true);
    assert.equal(report.network.effective, "offline");
    assert.equal(report.network.allowed, false);
    assert.equal(report.plan.path, path.relative(REPO_ROOT, planPath));
    assert.equal(report.outDir, reports);
    assert.deepEqual(report.resolvedInputs.values, { bam_path: input, out_dir: taskOutput });
    assert.deepEqual(JSON.parse(await readFile(path.join(reports, "report.json"), "utf8")), report);
    assert.equal(await readFile(input, "utf8"), contents);
    assert.equal(existsSync(path.join(originals, "report.json")), false);
    assert.equal(existsSync(path.join(reports, "workspace")), false);
    assert.equal(existsSync(taskOutput), false);
  }
);

test("real-server startup timeout and spawn errors terminate spawned child via stopChildProcess", async (t) => {
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await mkdir(outRoot, { recursive: true });
  const tempDir = await mkdtemp(path.join(outRoot, "unit-startup-leak-"));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
  });

  // 1. Simulated startup timeout with mock child verifies stopChild is called.
  const stopCalls: Array<{ child: unknown; sig: string | undefined }> = [];
  const fakeTimeoutChild = Object.assign(new EventEmitter(), {
    pid: 424242,
    exitCode: null as number | null,
    signalCode: null as string | null,
    stdout: new EventEmitter(),
    stderr: new EventEmitter(),
  });
  await assert.rejects(
    startRealServer({
      workspaceDir: tempDir,
      _deps: {
        daemonBin: "/fake/wgsextractd",
        daemonArgs: ["--port", "0"],
        startupTimeoutMs: 40,
        killTimeoutMs: 25,
        spawnImpl: () => fakeTimeoutChild,
        stopChild: (child: unknown, sig?: string) => {
          stopCalls.push({ child, sig });
          fakeTimeoutChild.signalCode = sig ?? "SIGTERM";
          fakeTimeoutChild.emit("exit", null, sig ?? "SIGTERM");
        },
      },
    }),
    /Timed out starting wgsextractd/
  );
  assert.equal(stopCalls.length, 1);
  assert.equal(stopCalls[0]?.child, fakeTimeoutChild);
  assert.equal(stopCalls[0]?.sig, "SIGTERM");

  // 2. Simulated spawn "error" event (e.g. ENOENT) is caught cleanly and invokes cleanup.
  const errorStopCalls: unknown[] = [];
  const fakeErrorChild = Object.assign(new EventEmitter(), {
    pid: 515151,
    exitCode: null as number | null,
    signalCode: null as string | null,
    stdout: new EventEmitter(),
    stderr: new EventEmitter(),
  });
  await assert.rejects(
    waitForChildStartup(fakeErrorChild, {
      label: "spawned-bridge",
      timeoutMs: 1_000,
      killTimeoutMs: 25,
      stopChild: (child: unknown) => {
        errorStopCalls.push(child);
        fakeErrorChild.signalCode = "SIGTERM";
        fakeErrorChild.emit("exit", null, "SIGTERM");
      },
      waitForReady: () => {
        queueMicrotask(() => {
          fakeErrorChild.emit("error", Object.assign(new Error("spawn ENOENT"), { code: "ENOENT" }));
        });
      },
    }),
    /spawn ENOENT/
  );
  assert.equal(errorStopCalls.length, 1);
  assert.equal(errorStopCalls[0], fakeErrorChild);

  // 3. Real hanging child process timing out is actually terminated via stopChildProcess.
  let spawnedRealChild: ReturnType<typeof spawn> | null = null;
  await assert.rejects(
    startRealServer({
      workspaceDir: tempDir,
      _deps: {
        daemonBin: process.execPath,
        daemonArgs: ["-e", "setInterval(() => {}, 1000)"],
        startupTimeoutMs: 80,
        killTimeoutMs: 500,
        spawnImpl: (...args: Parameters<typeof spawn>) => {
          const child = spawn(...args);
          spawnedRealChild = child;
          const closed = new Promise<void>((resolve) => child.once("close", () => resolve()));
          child.on("error", () => undefined);
          t.after(async () => {
            if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
            child.stdout?.destroy();
            child.stderr?.destroy();
            await closed;
          });
          return child;
        },
      },
    }),
    /Timed out starting wgsextractd/
  );
  assert.ok(spawnedRealChild !== null);
  const realChild: ReturnType<typeof spawn> = spawnedRealChild;
  assert.ok(
    realChild.exitCode !== null || realChild.signalCode !== null,
    "Expected timed-out real child process to be terminated"
  );
});

test("aborted runs report status 'aborted', stop --all immediately, and close owned resources", async (t) => {
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await mkdir(outRoot, { recursive: true });
  const tempDir = await mkdtemp(path.join(outRoot, "unit-abort-"));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
  });

  // 1. Mid-run abort during a single plan run.
  const singleController = new AbortController();
  let serverStopped = 0;
  let browserClosed = 0;
  let contextClosed = 0;
  let pageClosed = 0;
  const executedSingleSteps: string[] = [];

  const singleOutcome = await runTestPlan({
    planPath: path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json"),
    mode: "mock",
    outDir: path.join(tempDir, "single"),
    signal: singleController.signal,
    _deps: {
      startServer: () =>
        Promise.resolve({
          url: "http://127.0.0.1:41001",
          stop: () => {
            serverStopped += 1;
            return Promise.resolve();
          },
        }),
      launchBrowser: () =>
        Promise.resolve({
          newContext: () =>
            Promise.resolve({
              newPage: () =>
                Promise.resolve({
                  close: () => {
                    pageClosed += 1;
                    return Promise.resolve();
                  },
                }),
              close: () => {
                contextClosed += 1;
                return Promise.resolve();
              },
            }),
          close: () => {
            browserClosed += 1;
            return Promise.resolve();
          },
        }),
      attachObserver: () => ({
        getExternalRequestsBlocked: () => 0,
        getObservedOps: () => new Map(),
        clearStepOps: () => {},
      }),
      executeStep: (_page, step) => {
        executedSingleSteps.push(step.id);
        if (executedSingleSteps.length === 1) {
          singleController.abort();
        }
        return Promise.resolve([]);
      },
    },
  });

  assert.equal(singleOutcome.report.status, "aborted");
  assert.equal(singleOutcome.report.error?.code, "ERR_RUN_ABORTED");
  assert.equal(executedSingleSteps.length, 1);
  assert.equal(singleOutcome.report.summary.passed, 1);
  assert.equal(singleOutcome.report.summary.skipped, singleOutcome.report.summary.total - 1);
  assert.equal(serverStopped, 1);
  assert.equal(browserClosed, 1);
  assert.equal(contextClosed, 1);
  assert.ok(pageClosed >= 1);

  // 2. Abort across --all stops immediately without launching subsequent plans.
  const allController = new AbortController();
  let sharedServerStopped = 0;
  let sharedBrowserClosed = 0;
  const startedPlans = new Set<string>();

  const allOutcome = await runAllTestPlans({
    mode: "mock",
    allowNetwork: true,
    outDir: path.join(tempDir, "all"),
    signal: allController.signal,
    _deps: {
      startServer: () =>
        Promise.resolve({
          url: "http://127.0.0.1:41002",
          stop: () => {
            sharedServerStopped += 1;
            return Promise.resolve();
          },
        }),
      launchBrowser: () =>
        Promise.resolve({
          newContext: () =>
            Promise.resolve({
              newPage: () => Promise.resolve({ close: () => Promise.resolve() }),
              close: () => Promise.resolve(),
            }),
          close: () => {
            sharedBrowserClosed += 1;
            return Promise.resolve();
          },
        }),
      attachObserver: () => ({
        getExternalRequestsBlocked: () => 0,
        getObservedOps: () => new Map(),
        clearStepOps: () => {},
      }),
      executeStep: (_page, step) => {
        startedPlans.add(step.id);
        allController.abort();
        return Promise.resolve([]);
      },
    },
  });

  assert.equal(allOutcome.report.status, "aborted");
  assert.equal(allOutcome.results.length, 1, "Aborted --all run must not launch subsequent plans");
  assert.equal(allOutcome.results[0]?.report.status, "aborted");
  assert.equal(sharedServerStopped, 1);
  assert.equal(sharedBrowserClosed, 1);

  // 3. Pre-aborted --all never launches server, browser, or any plans and still reports "aborted".
  const preAborted = new AbortController();
  preAborted.abort();
  let preServerStarts = 0;
  let preBrowserLaunches = 0;
  const preOutcome = await runAllTestPlans({
    mode: "mock",
    allowNetwork: true,
    outDir: path.join(tempDir, "pre-aborted"),
    signal: preAborted.signal,
    _deps: {
      startServer: () => {
        preServerStarts += 1;
        return Promise.resolve({ url: "http://127.0.0.1:41003", stop: () => Promise.resolve() });
      },
      launchBrowser: () => {
        preBrowserLaunches += 1;
        return Promise.reject(new Error("should not launch"));
      },
    },
  });
  assert.equal(preOutcome.report.status, "aborted");
  assert.equal(preOutcome.results.length, 0);
  assert.equal(preServerStarts, 0);
  assert.equal(preBrowserLaunches, 0);
});

test("--real --server-json is rejected with actionable guidance and --desktop-url is accepted", async () => {
  assert.throws(
    () => parseRunnerArgs(["--all", "--real", "--server-json", "/tmp/server.json"]),
    (error: unknown) => {
      assert.ok(error instanceof PlanValidationError);
      assert.equal(error.code, "ERR_UNSUPPORTED_REAL_SERVER_JSON");
      assert.match(error.message, /wgsextractd/);
      assert.match(error.message, /--desktop-url/);
      assert.match(error.message, /--allow-network/);
      assert.match(error.message, /authorized running desktop server/);
      assert.doesNotMatch(error.message, /self.spawn|without --server-json/i);
      return true;
    }
  );

  await assert.rejects(
    runTestPlan({
      planPath: path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json"),
      mode: "real",
      dryRun: true,
      serverJson: "/tmp/server.json",
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSUPPORTED_REAL_SERVER_JSON"
  );

  await assert.rejects(
    runAllTestPlans({
      mode: "real",
      dryRun: true,
      allowNetwork: true,
      serverJson: "/tmp/server.json",
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSUPPORTED_REAL_SERVER_JSON"
  );

  const parsedDesktopUrl = parseRunnerArgs(["--all", "--real", "--desktop-url", "http://127.0.0.1:8787"]);
  assert.equal(parsedDesktopUrl.mode, "real");
  assert.equal(parsedDesktopUrl.url, "http://127.0.0.1:8787");

  assert.throws(
    () =>
      parseRunnerArgs(["--all", "--real", "--url", "http://127.0.0.1:8787", "--desktop-url", "http://127.0.0.1:8788"]),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_INVALID_ARGS"
  );
});

const HG19_TRIO_OVERRIDES = {
  trio_mother: "/data/mother.vcf.gz",
  trio_father: "/data/father.vcf.gz",
};

test("--all --real supports plan-scoped overrides and prevalidates all plans before launching servers/browsers", async () => {
  assert.deepEqual(parseOverrideKey("bam_path"), { planId: null, key: "bam_path" });
  assert.deepEqual(parseOverrideKey("aadr-2m-opt-in:ref_fasta"), { planId: "aadr-2m-opt-in", key: "ref_fasta" });
  assert.throws(() => parseOverrideKey("bad:extra:key"), PlanValidationError);
  assert.throws(() => parseOverrideKey(":ref_fasta"), PlanValidationError);

  const parsedArgs = parseRunnerArgs([
    "--all",
    "--real",
    "--allow-network",
    "--dry-run",
    "--override",
    "bam_path=/data/global.bam",
    "--override",
    "aadr-2m-opt-in:bam_path=/data/aadr.bam",
    "--override",
    "aadr-2m-opt-in:ref_fasta=/data/hg19.fa.gz",
    "--override",
    "fresh-install-hs38dh-ladan-microarray:mygenomes_library=/data/mygenomes",
  ]);
  assert.deepEqual(parsedArgs.overrides, {
    bam_path: "/data/global.bam",
    "aadr-2m-opt-in:bam_path": "/data/aadr.bam",
    "aadr-2m-opt-in:ref_fasta": "/data/hg19.fa.gz",
    "fresh-install-hs38dh-ladan-microarray:mygenomes_library": "/data/mygenomes",
  });

  // Scoped override takes precedence over global override for its target plan.
  const selectedAadr = selectPlanOverrides("aadr-2m-opt-in", parsedArgs.overrides, {
    knownPlanIds: EXPECTED_SHIPPED_IDS,
  });
  assert.deepEqual(selectedAadr, {
    bam_path: "/data/aadr.bam",
    ref_fasta: "/data/hg19.fa.gz",
  });

  const trioOverrides = {
    "fresh-install-default-hg19-test-genome:trio_mother": HG19_TRIO_OVERRIDES.trio_mother,
    "fresh-install-default-hg19-test-genome:trio_father": HG19_TRIO_OVERRIDES.trio_father,
  };
  const dryAllReal = await runAllTestPlans({
    mode: "real",
    dryRun: true,
    allowNetwork: true,
    overrides: { ...parsedArgs.overrides, ...trioOverrides },
  });
  assert.equal(dryAllReal.report.status, "passed");
  assert.equal(dryAllReal.results.length, 4);
  const byId = new Map(dryAllReal.results.map(({ report }) => [report.plan.id, report]));
  assert.equal(byId.get("aadr-2m-opt-in")?.resolvedInputs.values.bam_path, "/data/aadr.bam");
  assert.equal(byId.get("aadr-2m-opt-in")?.resolvedInputs.values.ref_fasta, "/data/hg19.fa.gz");
  assert.equal(byId.get("fresh-install-hs38dh-ladan-microarray")?.resolvedInputs.values.bam_path, "/data/global.bam");
  assert.equal(
    byId.get("fresh-install-hs38dh-ladan-microarray")?.resolvedInputs.values.mygenomes_library,
    "/data/mygenomes"
  );

  // Prevalidation catches missing required override on a later plan BEFORE launching any server or browser.
  let serverStarts = 0;
  let browserLaunches = 0;
  await assert.rejects(
    runAllTestPlans({
      mode: "real",
      dryRun: false,
      allowNetwork: true,
      overrides: {
        bam_path: "/data/global.bam",
        "aadr-2m-opt-in:ref_fasta": "/data/hg19.fa.gz",
        ...trioOverrides,
        // Missing fresh-install-hs38dh-ladan-microarray:mygenomes_library
      },
      _deps: {
        startServer: () => {
          serverStarts += 1;
          return Promise.resolve({ url: "http://127.0.0.1:41004", stop: () => Promise.resolve() });
        },
        launchBrowser: () => {
          browserLaunches += 1;
          return Promise.reject(new Error("should not launch browser"));
        },
      },
    }),
    (error: unknown) =>
      error instanceof PlanValidationError &&
      error.code === "ERR_MISSING_OVERRIDE" &&
      error.message.includes("mygenomes_library")
  );
  assert.equal(serverStarts, 0);
  assert.equal(browserLaunches, 0);

  // Unknown plan id in scoped override is also rejected up front.
  await assert.rejects(
    runAllTestPlans({
      mode: "real",
      dryRun: true,
      allowNetwork: true,
      overrides: {
        ...parsedArgs.overrides,
        "nonexistent-plan:bam_path": "/data/nope.bam",
      },
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_INVALID_OVERRIDE"
  );
});

test("assertApiOpStatus rejects 'submitted' when 'succeeded' is expected and requires terminal completion", async () => {
  const onlySubmitted = new Map([["microarray/make", "submitted"]]);
  await assert.rejects(
    assertApiOpStatus({
      op: "microarray/make",
      expected: "succeeded",
      observer: { getObservedOps: () => new Map(onlySubmitted) },
      timeoutMs: 80,
      wait: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 15))),
    }),
    /Expected operation "microarray\/make" with status "succeeded", observed "submitted"/
  );

  // Failing terminal job fails fast.
  const failedOps = new Map([["microarray/make", "failed"]]);
  await assert.rejects(
    assertApiOpStatus({
      op: "microarray/make",
      expected: "succeeded",
      observer: { getObservedOps: () => new Map(failedOps) },
      timeoutMs: 5_000,
    }),
    /observed terminal "failed"/
  );

  // Clean transition from submitted -> succeeded passes.
  const transitioning = new Map([["microarray/make", "submitted"]]);
  let polls = 0;
  const finalStatus = await assertApiOpStatus({
    op: "microarray/make",
    expected: "succeeded",
    observer: {
      getObservedOps: () => new Map(transitioning),
      pollOpStatus(op) {
        polls += 1;
        if (polls >= 2) transitioning.set(op, "succeeded");
        return Promise.resolve();
      },
    },
    timeoutMs: 500,
    wait: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 10))),
  });
  assert.equal(finalStatus, "succeeded");
  assert.ok(polls >= 2);
});

test("assertSubmittedPayloadMatches validates every declared microarray parameter and rejects format drift", () => {
  assert.deepEqual(normalizeMicroarrayFormats(["23andme_v5", "ancestry_v2", "myheritage_v2", "ftdna_v3"]), [
    "23andme_v5",
    "ancestry_v2ab",
    "ftdna_v3",
    "myheritage_v2",
  ]);

  const declared = {
    input: "{{input.bam_path}}",
    ref: "{{input.ref_fasta}}",
    outdir: "{{input.out_dir}}",
    formats: ["aadr_2m"],
    aadr_sample_id: "{{input.aadr_sample_id}}",
    aadr_sex: "{{input.aadr_sex}}",
  };
  const resolvedInputs = {
    values: {
      bam_path: "/data/sample.bam",
      ref_fasta: "/data/hg19.fa.gz",
      out_dir: "/data/out/aadr",
      aadr_sample_id: "research_sample",
      aadr_sex: "U",
    },
    options: {},
  };

  assert.doesNotThrow(() =>
    assertSubmittedPayloadMatches(
      "microarray/make",
      declared,
      {
        input: "/data/sample.bam",
        ref: "/data/hg19.fa.gz",
        outdir: "/data/out/aadr",
        formats: "aadr_2m",
        aadr_sample_id: "research_sample",
        aadr_sex: "U",
        call_reasons: false,
      },
      { resolvedInputs }
    )
  );

  // Leaked default formats must fail.
  assert.throws(
    () =>
      assertSubmittedPayloadMatches(
        "microarray/make",
        declared,
        {
          input: "/data/sample.bam",
          ref: "/data/hg19.fa.gz",
          outdir: "/data/out/aadr",
          formats: "all,23andme_v5,aadr_2m",
          aadr_sample_id: "research_sample",
          aadr_sex: "U",
        },
        { resolvedInputs }
      ),
    /parameter "formats": expected "aadr_2m", got "all,23andme_v5,aadr_2m"/
  );

  // Missing declared outdir must fail.
  assert.throws(
    () =>
      assertSubmittedPayloadMatches(
        "microarray/make",
        declared,
        {
          input: "/data/sample.bam",
          ref: "/data/hg19.fa.gz",
          formats: "aadr_2m",
          aadr_sample_id: "research_sample",
          aadr_sex: "U",
        },
        { resolvedInputs }
      ),
    /missing declared parameter "outdir"/
  );
});

test("output confinement refuses symlinks at report.json, steps/, step logs, per-plan subdirs, and default out root", async (t) => {
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await mkdir(outRoot, { recursive: true });
  const tempDir = await mkdtemp(path.join(outRoot, "unit-child-symlinks-"));
  await mkdir(path.join(REPO_ROOT, "tmp"), { recursive: true });
  const outsideDir = await mkdtemp(path.join(REPO_ROOT, "tmp", "wgse-outside-target-"));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
    await rm(outsideDir, { recursive: true, force: true });
  });

  const offlinePath = path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json");

  // 1. Existing symlink at <outDir>/report.json pointing outside out/ must be refused in BOTH --dry-run and normal run.
  const reportLinkOut = path.join(tempDir, "report-symlink");
  await mkdir(reportLinkOut, { recursive: true });
  const outsideReportTarget = path.join(outsideDir, "escaped-report.json");
  await symlink(outsideReportTarget, path.join(reportLinkOut, "report.json"));

  await assert.rejects(
    runTestPlan({ planPath: offlinePath, dryRun: true, outDir: reportLinkOut }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  assert.equal(existsSync(outsideReportTarget), false, "--dry-run must never write through report.json symlink");

  let serverStarts = 0;
  await assert.rejects(
    runTestPlan({
      planPath: offlinePath,
      mode: "mock",
      dryRun: false,
      outDir: reportLinkOut,
      _deps: {
        startServer: () => {
          serverStarts += 1;
          return Promise.resolve({ url: "http://127.0.0.1:41010", stop: () => Promise.resolve() });
        },
      },
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  assert.equal(serverStarts, 0, "Normal run must refuse symlinked report.json before launching server");
  assert.equal(existsSync(outsideReportTarget), false, "Normal run must never write through report.json symlink");

  // 2. Existing symlink at <outDir>/steps pointing outside out/ must be refused before mkdir/writeFile.
  const stepsLinkOut = path.join(tempDir, "steps-symlink");
  await mkdir(stepsLinkOut, { recursive: true });
  const outsideStepsTarget = path.join(outsideDir, "escaped-steps");
  await symlink(outsideStepsTarget, path.join(stepsLinkOut, "steps"));

  await assert.rejects(
    runTestPlan({
      planPath: offlinePath,
      mode: "mock",
      dryRun: false,
      outDir: stepsLinkOut,
      _deps: {
        startServer: () => {
          serverStarts += 1;
          return Promise.resolve({ url: "http://127.0.0.1:41011", stop: () => Promise.resolve() });
        },
      },
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  assert.equal(serverStarts, 0, "Normal run must refuse symlinked steps/ before launching server");
  assert.equal(existsSync(outsideStepsTarget), false, "Must never create or write inside symlinked steps/ target");

  // 3. Symlink at a derived step log file <outDir>/steps/01-<step>.log pointing outside out/ must be refused.
  const stepLogLinkOut = path.join(tempDir, "step-log-symlink");
  const { plan } = loadPlanFile(offlinePath);
  const firstStepId = plan.executionOrder[0];
  await mkdir(path.join(stepLogLinkOut, "steps"), { recursive: true });
  const outsideLogTarget = path.join(outsideDir, "escaped-step.log");
  await symlink(outsideLogTarget, path.join(stepLogLinkOut, "steps", `01-${firstStepId}.log`));

  await assert.rejects(
    runTestPlan({
      planPath: offlinePath,
      mode: "mock",
      dryRun: false,
      outDir: stepLogLinkOut,
      _deps: {
        startServer: () => {
          serverStarts += 1;
          return Promise.resolve({ url: "http://127.0.0.1:41012", stop: () => Promise.resolve() });
        },
      },
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  assert.equal(existsSync(outsideLogTarget), false, "Must never write through symlinked step log");

  // 4. Under --all, symlinks at aggregate report.json or per-plan subdir must be refused (including --dry-run).
  const allAggregateLinkOut = path.join(tempDir, "all-agg-symlink");
  await mkdir(allAggregateLinkOut, { recursive: true });
  const outsideAggTarget = path.join(outsideDir, "escaped-aggregate.json");
  await symlink(outsideAggTarget, path.join(allAggregateLinkOut, "report.json"));
  await assert.rejects(
    runAllTestPlans({ dryRun: true, allowNetwork: true, outDir: allAggregateLinkOut }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  assert.equal(existsSync(outsideAggTarget), false);

  const allSubdirLinkOut = path.join(tempDir, "all-subdir-symlink");
  await mkdir(allSubdirLinkOut, { recursive: true });
  const outsidePlanDir = path.join(outsideDir, "escaped-plan-dir");
  await symlink(outsidePlanDir, path.join(allSubdirLinkOut, "post-v063-mini-opt-in"));
  await assert.rejects(
    runAllTestPlans({ dryRun: true, allowNetwork: true, outDir: allSubdirLinkOut }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
  assert.equal(existsSync(outsidePlanDir), false);

  // 5. Default output path (outDir omitted) must still enforce containment if out/next-test-plans is a symlink outside out/.
  const fakeRepo = path.join(outsideDir, "fake-repo");
  await mkdir(path.join(fakeRepo, "out"), { recursive: true });
  await symlink(path.join(outsideDir, "escaped-default-root"), path.join(fakeRepo, "out", "next-test-plans"));
  assert.throws(
    () => resolveOutputDir(null, { repoRoot: fakeRepo }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNSAFE_OUT_DIR"
  );
});

test("runAllTestPlans catches abort during shared mock startup and writes structured 'aborted' report", async (t) => {
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await mkdir(outRoot, { recursive: true });
  const tempDir = await mkdtemp(path.join(outRoot, "unit-abort-shared-startup-"));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
  });

  // 1. Abort while waitForChildStartup is waiting for the shared mock server to become ready.
  const startupController = new AbortController();
  const stopCalls: Array<{ sig: string | undefined }> = [];
  let browserLaunches = 0;
  const fakeChild = Object.assign(new EventEmitter(), {
    pid: 626262,
    exitCode: null as number | null,
    signalCode: null as string | null,
    stdout: new EventEmitter(),
    stderr: new EventEmitter(),
  });

  const serverAbortOut = path.join(tempDir, "abort-during-server-start");
  const outcome = await runAllTestPlans({
    mode: "mock",
    allowNetwork: true,
    outDir: serverAbortOut,
    signal: startupController.signal,
    _deps: {
      startServer: async ({ signal }) => {
        const started = await waitForChildStartup(fakeChild, {
          label: "mock preview bridge",
          signal: signal as AbortSignal,
          timeoutMs: 5_000,
          killTimeoutMs: 25,
          stopChild: (_child, sig) => {
            stopCalls.push({ sig });
            fakeChild.signalCode = sig ?? "SIGTERM";
            fakeChild.emit("exit", null, sig ?? "SIGTERM");
          },
          waitForReady: () => {
            queueMicrotask(() => startupController.abort());
          },
        });
        return { url: `http://127.0.0.1:${String(started.value)}`, stop: () => started.stop() };
      },
      launchBrowser: () => {
        browserLaunches += 1;
        return Promise.reject(new Error("should not launch browser after server startup abort"));
      },
    },
  });

  assert.equal(outcome.report.status, "aborted");
  assert.equal(outcome.report.error?.code, "ERR_RUN_ABORTED");
  assert.deepEqual(outcome.report.plans, []);
  assert.equal(outcome.results.length, 0);
  assert.equal(browserLaunches, 0);
  assert.equal(stopCalls.length, 1);
  assert.ok(outcome.reportPath && existsSync(outcome.reportPath));

  const diskReport = JSON.parse(await readFile(outcome.reportPath, "utf8")) as {
    status: string;
    error?: { code: string };
    plans: unknown[];
  };
  assert.equal(diskReport.status, "aborted");
  assert.equal(diskReport.error?.code, "ERR_RUN_ABORTED");
  assert.deepEqual(diskReport.plans, []);

  // 2. Abort during shared browser launch still stops the already-started shared server and writes 'aborted' report.
  const browserController = new AbortController();
  let sharedServerStopped = 0;
  const browserAbortOut = path.join(tempDir, "abort-during-browser-launch");
  const browserAbortOutcome = await runAllTestPlans({
    mode: "mock",
    allowNetwork: true,
    outDir: browserAbortOut,
    signal: browserController.signal,
    _deps: {
      startServer: () =>
        Promise.resolve({
          url: "http://127.0.0.1:41020",
          stop: () => {
            sharedServerStopped += 1;
            return Promise.resolve();
          },
        }),
      launchBrowser: () => {
        browserController.abort();
        const err = Object.assign(new Error("Browser launch aborted"), {
          name: "AbortError",
          code: "ERR_RUN_ABORTED",
        });
        return Promise.reject(err);
      },
    },
  });
  assert.equal(browserAbortOutcome.report.status, "aborted");
  assert.equal(sharedServerStopped, 1, "Shared server started before browser abort must be stopped");
  assert.ok(browserAbortOutcome.reportPath && existsSync(browserAbortOutcome.reportPath));
});

test("real API observer binds terminal 'succeeded' strictly to the current step's jobId across consecutive qc/multiqc steps", async () => {
  const baseUrl = "http://127.0.0.1:8787";
  const pageEvents = new EventEmitter();
  const jobStore = new Map<string, { id: string; op: string; status: string }>([
    ["job-multiqc-1", { id: "job-multiqc-1", op: "qc/multiqc", status: "running" }],
    ["job-multiqc-2", { id: "job-multiqc-2", op: "qc/multiqc", status: "running" }],
  ]);
  const polledEndpoints: string[] = [];

  const fakePage = {
    on(event: "response", listener: (response: unknown) => void) {
      pageEvents.on(event, listener);
    },
    request: {
      get(url: string) {
        polledEndpoints.push(url);
        const match = /\/jobs\/([^/]+)$/.exec(url);
        const job = match?.[1] ? jobStore.get(decodeURIComponent(match[1])) : null;
        return Promise.resolve({
          ok: () => Boolean(job),
          json: () => Promise.resolve(job),
        });
      },
    },
  };

  function emitResponse(method: string, pathname: string, body: unknown, postBody: unknown = {}) {
    pageEvents.emit("response", {
      url: () => `${baseUrl}${pathname}`,
      ok: () => true,
      request: () => ({
        method: () => method,
        postDataJSON: () => postBody,
        headers: () => ({}),
      }),
      json: () => Promise.resolve(body),
    });
  }

  const observer = attachRealApiObserver(fakePage, { baseUrl });

  // Step 1: submit first qc/multiqc job (job-multiqc-1) and let it succeed.
  observer.clearStepOps();
  emitResponse("POST", "/v1/ops/qc/multiqc", { id: "job-multiqc-1", op: "qc/multiqc", status: "running" });
  await Promise.resolve();
  jobStore.set("job-multiqc-1", { id: "job-multiqc-1", op: "qc/multiqc", status: "succeeded" });
  emitResponse("GET", "/v1/jobs", {
    jobs: [{ id: "job-multiqc-1", op: "qc/multiqc", status: "succeeded" }],
  });
  await Promise.resolve();

  const step1Status = await assertApiOpStatus({
    op: "qc/multiqc",
    expected: "succeeded",
    observer,
    timeoutMs: 200,
    wait: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 10))),
  });
  assert.equal(step1Status, "succeeded");

  // Step 2: reset per-step state, submit second qc/multiqc job (job-multiqc-2) which is STILL running,
  // while GET /v1/jobs, GET /api/next/jobs, and GET /v1/jobs/job-multiqc-1 report job-multiqc-1 as succeeded!
  observer.clearStepOps();
  polledEndpoints.length = 0;

  // Historical listing before Step 2 submits must NOT mark qc/multiqc succeeded.
  emitResponse("GET", "/v1/jobs", {
    jobs: [{ id: "job-multiqc-1", op: "qc/multiqc", status: "succeeded" }],
  });
  await Promise.resolve();
  assert.equal(observer.getObservedOps().get("qc/multiqc"), undefined);

  // Step 2 submits job-multiqc-2 (running).
  emitResponse("POST", "/v1/ops/qc/multiqc", { id: "job-multiqc-2", op: "qc/multiqc", status: "running" });
  await Promise.resolve();

  // Server returns completed job-multiqc-1 alongside still-running job-multiqc-2 across all job endpoints.
  emitResponse("GET", "/v1/jobs", {
    jobs: [
      { id: "job-multiqc-1", op: "qc/multiqc", status: "succeeded" },
      { id: "job-multiqc-2", op: "qc/multiqc", status: "running" },
    ],
  });
  emitResponse("GET", "/api/next/jobs", {
    jobs: [
      { id: "job-multiqc-1", op: "qc/multiqc", status: "succeeded" },
      { id: "job-multiqc-2", op: "qc/multiqc", status: "running" },
    ],
  });
  emitResponse("GET", "/v1/jobs/job-multiqc-1", {
    id: "job-multiqc-1",
    op: "qc/multiqc",
    status: "succeeded",
  });
  await Promise.resolve();

  // Step 2 MUST NOT pass on job-multiqc-1's terminal "succeeded" status while job-multiqc-2 is still running!
  await assert.rejects(
    assertApiOpStatus({
      op: "qc/multiqc",
      expected: "succeeded",
      observer,
      timeoutMs: 80,
      wait: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 15))),
    }),
    /Expected operation "qc\/multiqc" with status "succeeded", observed "running"/
  );
  assert.ok(
    polledEndpoints.length > 0 && polledEndpoints.every((url) => url.endsWith("/jobs/job-multiqc-2")),
    `Expected pollOpStatus to poll only job-multiqc-2, got: ${polledEndpoints.join(", ")}`
  );

  // Once job-multiqc-2 itself reaches terminal "succeeded", Step 2 passes cleanly.
  jobStore.set("job-multiqc-2", { id: "job-multiqc-2", op: "qc/multiqc", status: "succeeded" });
  const step2Status = await assertApiOpStatus({
    op: "qc/multiqc",
    expected: "succeeded",
    observer,
    timeoutMs: 300,
    wait: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 15))),
  });
  assert.equal(step2Status, "succeeded");

  // Step 3: An ID-less POST (even with terminal status in body or a concurrent newly-created
  // same-op job appearing in GET /v1/jobs) MUST NOT falsely satisfy terminal "succeeded".
  observer.clearStepOps();
  emitResponse("POST", "/v1/ops/qc/multiqc", { op: "qc/multiqc", status: "succeeded" });
  emitResponse("GET", "/v1/jobs", {
    jobs: [
      {
        id: "job-multiqc-concurrent",
        op: "qc/multiqc",
        status: "succeeded",
        created_at: new Date().toISOString(),
      },
    ],
  });
  await Promise.resolve();
  await assert.rejects(
    assertApiOpStatus({
      op: "qc/multiqc",
      expected: "succeeded",
      observer,
      timeoutMs: 80,
      wait: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 15))),
    }),
    /Expected operation "qc\/multiqc" with status "succeeded", observed "submitted"/
  );

  // Step 4: An identified, still-running POST followed by an ID-less same-op POST reporting
  // terminal "succeeded" MUST NOT satisfy terminal success for the bound running job.
  observer.clearStepOps();
  jobStore.set("job-multiqc-4", { id: "job-multiqc-4", op: "qc/multiqc", status: "running" });
  emitResponse("POST", "/v1/ops/qc/multiqc", { id: "job-multiqc-4", op: "qc/multiqc", status: "running" });
  emitResponse("POST", "/v1/ops/qc/multiqc", { op: "qc/multiqc", status: "succeeded" });
  await Promise.resolve();
  await assert.rejects(
    assertApiOpStatus({
      op: "qc/multiqc",
      expected: "succeeded",
      observer,
      timeoutMs: 80,
      wait: (ms) => new Promise((resolve) => setTimeout(resolve, Math.min(ms, 15))),
    }),
    /Expected operation "qc\/multiqc" with status "succeeded", observed "submitted"/
  );
});

type FakeObserverResponseOptions = {
  postBody?: unknown;
  requestHeaders?: Record<string, string>;
  jsonDelayMs?: number;
};

function createFakeRealObserverPage(jobStore = new Map<string, { id: string; status: string }>()) {
  const baseUrl = "http://127.0.0.1:8787";
  const pageEvents = new EventEmitter();
  const jsonReadPaths: string[] = [];
  const fakePage = {
    on(event: "response", listener: (response: unknown) => void) {
      pageEvents.on(event, listener);
    },
    request: {
      get(url: string) {
        const match = /\/jobs\/([^/]+)$/.exec(url);
        const job = match?.[1] ? jobStore.get(decodeURIComponent(match[1])) : undefined;
        return Promise.resolve({ ok: () => Boolean(job), json: () => Promise.resolve(job) });
      },
    },
  };
  const observer = attachRealApiObserver(fakePage, { baseUrl });
  const emitResponse = (
    method: string,
    pathname: string,
    body: unknown,
    { postBody = {}, requestHeaders = {}, jsonDelayMs = 0 }: FakeObserverResponseOptions = {}
  ) => {
    pageEvents.emit("response", {
      url: () => `${baseUrl}${pathname}`,
      ok: () => true,
      request: () => ({
        method: () => method,
        postDataJSON: () => postBody,
        headers: () => requestHeaders,
      }),
      json: () => {
        jsonReadPaths.push(pathname);
        return new Promise((resolve) => setTimeout(() => resolve(body), jsonDelayMs));
      },
    });
  };
  return { observer, emitResponse, jobStore, jsonReadPaths };
}

const settleObserver = () => new Promise((resolve) => setTimeout(resolve, 30));
const fastObserverWait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, Math.min(ms, 5)));

function assertObservedOp(observer: { getObservedOps(): Map<string, string> }, op: string, expected: string) {
  return assertApiOpStatus({ op, expected: expected as "succeeded", observer, timeoutMs: 60, wait: fastObserverWait });
}

test("real API observer requires every same-op sibling job (verify-hg19 ref/check pair) to succeed", async () => {
  // Mixed results, whichever POST body resolves last: a failed sibling must fail the step.
  for (const [verifyDelay, countDelay] of [
    [0, 10],
    [10, 0],
  ]) {
    const { observer, emitResponse } = createFakeRealObserverPage();
    observer.clearStepOps();
    emitResponse("POST", "/api/next/references/check", { job: { id: "verify-1" } }, { jsonDelayMs: verifyDelay });
    emitResponse("POST", "/api/next/references/check", { job: { id: "countn-2" } }, { jsonDelayMs: countDelay });
    await settleObserver();
    emitResponse("GET", "/api/next/jobs", {
      jobs: [
        { id: "verify-1", status: "failed" },
        { id: "countn-2", status: "succeeded" },
      ],
    });
    await settleObserver();
    await assert.rejects(
      assertObservedOp(observer, "ref/check", "succeeded"),
      /Expected operation "ref\/check" with status "succeeded", observed terminal "failed"/
    );
  }

  // A terminal failure listed before both POST bodies resolve still binds to its sibling.
  {
    const { observer, emitResponse } = createFakeRealObserverPage();
    observer.clearStepOps();
    emitResponse("POST", "/api/next/references/check", { job: { id: "verify-1" } }, { jsonDelayMs: 15 });
    emitResponse("POST", "/api/next/references/check", { job: { id: "countn-2" } }, { jsonDelayMs: 5 });
    emitResponse("GET", "/api/next/jobs", {
      jobs: [
        { id: "countn-2", status: "succeeded" },
        { id: "verify-1", status: "cancelled" },
      ],
    });
    await settleObserver();
    await assert.rejects(assertObservedOp(observer, "ref/check", "succeeded"), /observed terminal "cancelled"/);
  }

  // One succeeded sibling cannot hide a still-running one; the step passes once both succeed.
  {
    const jobStore = new Map([["countn-2", { id: "countn-2", status: "running" }]]);
    const { observer, emitResponse } = createFakeRealObserverPage(jobStore);
    observer.clearStepOps();
    emitResponse("POST", "/api/next/references/check", { job: { id: "verify-1" } });
    emitResponse("POST", "/api/next/references/check", { job: { id: "countn-2" } }, { jsonDelayMs: 10 });
    emitResponse("GET", "/api/next/jobs", {
      jobs: [
        { id: "verify-1", status: "succeeded" },
        { id: "countn-2", status: "running" },
      ],
    });
    await settleObserver();
    await assert.rejects(
      assertObservedOp(observer, "ref/check", "succeeded"),
      /Expected operation "ref\/check" with status "succeeded", observed "running"/
    );
    jobStore.set("countn-2", { id: "countn-2", status: "succeeded" });
    assert.equal(await assertObservedOp(observer, "ref/check", "succeeded"), "succeeded");
  }

  // All-success: both siblings succeeded, regardless of body order.
  {
    const { observer, emitResponse } = createFakeRealObserverPage();
    observer.clearStepOps();
    emitResponse("POST", "/api/next/references/check", { job: { id: "verify-1" } }, { jsonDelayMs: 10 });
    emitResponse("POST", "/api/next/references/check", { job: { id: "countn-2" } });
    await settleObserver();
    emitResponse("GET", "/api/next/jobs", {
      jobs: [
        { id: "verify-1", status: "succeeded" },
        { id: "countn-2", status: "succeeded" },
      ],
    });
    await settleObserver();
    assert.equal(await assertObservedOp(observer, "ref/check", "succeeded"), "succeeded");
  }
});

test("real API observer keeps explicit-ID and ID-less same-op siblings strict and step-isolated", async () => {
  // Explicit X-WGSE-Job-ID binds even when the POST body carries no ID.
  {
    const { observer, emitResponse } = createFakeRealObserverPage();
    observer.clearStepOps();
    emitResponse("POST", "/v1/ops/inspect", { status: "running" }, { requestHeaders: { "x-wgse-job-id": "uuid-1" } });
    emitResponse("GET", "/v1/jobs", { jobs: [{ id: "uuid-1", status: "succeeded" }] });
    await settleObserver();
    assert.equal(await assertObservedOp(observer, "inspect", "succeeded"), "succeeded");
  }

  // A succeeded explicit-ID job cannot hide an ID-less sibling whose outcome is unknowable.
  {
    const { observer, emitResponse } = createFakeRealObserverPage();
    observer.clearStepOps();
    emitResponse("POST", "/v1/ops/inspect", {}, { requestHeaders: { "x-wgse-job-id": "uuid-1" } });
    emitResponse("POST", "/v1/ops/inspect", { status: "succeeded" });
    emitResponse("GET", "/v1/jobs", { jobs: [{ id: "uuid-1", status: "succeeded" }] });
    await settleObserver();
    await assert.rejects(assertObservedOp(observer, "inspect", "succeeded"), /observed "submitted"/);
  }

  // A sibling POST body from the previous step that resolves late does not join the next step.
  {
    const { observer, emitResponse } = createFakeRealObserverPage();
    observer.clearStepOps();
    emitResponse("POST", "/api/next/references/check", { job: { id: "old-check" } }, { jsonDelayMs: 15 });
    observer.clearStepOps();
    emitResponse("POST", "/api/next/references/check", { job: { id: "new-check" } });
    emitResponse("GET", "/api/next/jobs", {
      jobs: [
        { id: "old-check", status: "failed" },
        { id: "new-check", status: "succeeded" },
      ],
    });
    await settleObserver();
    assert.equal(await assertObservedOp(observer, "ref/check", "succeeded"), "succeeded");
  }
});

test("real API observer records reference downloads only for returned jobs and labels ancestry data/get", async () => {
  const { observer, emitResponse } = createFakeRealObserverPage();
  observer.clearStepOps();
  const approved = { kind: "reference", id: "hg19", approval: "ticket" };
  emitResponse("POST", "/api/next/references/download", { consent: { mode: "blocked" } }, { postBody: approved });
  emitResponse("POST", "/api/next/references/download", { consent: { approval: "fresh" } }, { postBody: approved });
  emitResponse("POST", "/api/next/references/download", { uncertain: true }, { postBody: approved });
  emitResponse("POST", "/api/next/references/download", { installed: true }, { postBody: approved });
  await settleObserver();
  assert.equal(observer.getObservedOps().get("ref/get"), undefined);
  await assert.rejects(assertObservedOp(observer, "ref/get", "submitted"), /observed "none"/);

  emitResponse(
    "POST",
    "/api/next/references/download",
    { job: { id: "anc-1" } },
    { postBody: { kind: "ancestry", id: "hgdp1kg-v1", approval: "ticket" } }
  );
  emitResponse("POST", "/api/next/references/download", { job: { id: "hg19-1" } }, { postBody: approved });
  await settleObserver();
  const observed = observer.getObservedOps();
  assert.equal(observed.get("data/get"), "submitted");
  assert.equal(observed.get("ref/get"), "submitted");
  emitResponse("GET", "/api/next/jobs", {
    jobs: [
      { id: "anc-1", status: "succeeded" },
      { id: "hg19-1", status: "running" },
    ],
  });
  await settleObserver();
  assert.equal(await assertObservedOp(observer, "data/get", "succeeded"), "succeeded");
  await assert.rejects(assertObservedOp(observer, "ref/get", "succeeded"), /observed "running"/);
});

test("real API observer does not read the global job event streams as job details", async () => {
  const { observer, emitResponse, jsonReadPaths } = createFakeRealObserverPage();
  observer.clearStepOps();
  emitResponse("POST", "/v1/ops/inspect", { id: "job-1", status: "running" });
  emitResponse("GET", "/api/next/jobs/events", { id: "job-1", status: "succeeded" });
  emitResponse("GET", "/v1/jobs/events", { id: "job-1", status: "succeeded" });
  await settleObserver();
  assert.deepEqual(jsonReadPaths, ["/v1/ops/inspect"]);
  assert.equal(observer.getObservedOps().get("inspect"), "submitted");

  emitResponse("GET", "/api/next/jobs/job-1", { id: "job-1", status: "succeeded" });
  await settleObserver();
  assert.equal(await assertObservedOp(observer, "inspect", "succeeded"), "succeeded");
});

test("mock bridge answers unknown job details with 404 instead of another job", async () => {
  type FakeRoute = {
    request(): { url(): string; postDataJSON(): unknown; method(): string; headers(): Record<string, string> };
    fulfill(response: { status?: number; json?: unknown }): Promise<void>;
  };
  const baseUrl = "http://127.0.0.1:8788";
  const routes = new Map<unknown, (route: FakeRoute) => unknown>();
  const fakePage = {
    once() {},
    addInitScript: () => Promise.resolve(),
    route(pattern: unknown, handler: (route: FakeRoute) => unknown) {
      routes.set(pattern, handler);
      return Promise.resolve();
    },
  };
  await attachMockDesktopBridge(fakePage, { baseUrl, allowNetwork: false, workspace: "/fixture", log: () => {} });
  const call = async (pattern: string, url: string, postBody: unknown = {}) => {
    const handler = routes.get(`${baseUrl}${pattern}`);
    assert.ok(handler, `route ${pattern} registered`);
    let fulfilled: { status?: number; json?: unknown } | undefined;
    await handler({
      request: () => ({ url: () => url, postDataJSON: () => postBody, method: () => "POST", headers: () => ({}) }),
      fulfill: (response) => {
        fulfilled = response;
        return Promise.resolve();
      },
    });
    return fulfilled;
  };

  const submitted = await call("/api/next/references/check", `${baseUrl}/api/next/references/check`);
  const knownId = (submitted?.json as { job: { id: string } }).job.id;
  const known = await call("/api/next/jobs/*", `${baseUrl}/api/next/jobs/${knownId}`);
  assert.equal((known?.json as { id: string }).id, knownId);
  const unknown = await call("/api/next/jobs/*", `${baseUrl}/api/next/jobs/not-a-job`);
  assert.equal(unknown?.status, 404);

  const ancestry = await call("/api/next/references/download", `${baseUrl}/api/next/references/download`, {
    kind: "ancestry",
    id: "hgdp1kg-v1",
    approval: "fixture",
  });
  const ancestryId = (ancestry?.json as { job: { id: string } }).job.id;
  const ancestryJob = await call("/api/next/jobs/*", `${baseUrl}/api/next/jobs/${ancestryId}`);
  assert.equal((ancestryJob?.json as { op: string }).op, "data/get");
});

// Fake Playwright page for executeBrowserStep: locators always resolve and requests are
// synthetic in-memory events, so these regressions never start a browser or contact a server.
type FakeStepRequest = {
  url(): string;
  method(): string;
  postDataJSON(): unknown;
  headers(): Record<string, string>;
};
type PendingPost = { respond(body: unknown, options?: { ok?: boolean }): void; fail(): void };
type FakeLocator = {
  first(): FakeLocator;
  and(other: unknown): FakeLocator;
  nth(index: number): FakeLocator;
  locator(query: string): FakeLocator;
  getByRole(role: string, options?: { name?: string | RegExp }): FakeLocator;
  getByText(text: string, options?: { exact?: boolean }): FakeLocator;
  waitFor(options?: unknown): Promise<void>;
  click(options?: unknown): Promise<void>;
  fill(value: string, options?: unknown): Promise<void>;
  check(options?: unknown): Promise<void>;
  uncheck(options?: unknown): Promise<void>;
  selectOption(value: string, options?: unknown): Promise<void>;
  count(): Promise<number>;
  isVisible(): Promise<boolean>;
  getAttribute(name: string): Promise<string | null>;
  evaluate<T>(fn: (element: { tagName: string; scrollWidth: number; clientWidth: number }) => T): Promise<T>;
};
type StepHarness = {
  writes: Array<{ path: string; value: unknown }>;
  logs: string[];
  observer: ReturnType<typeof attachRealApiObserver>;
  /** Starts a POST now; it answers only when `respond` is called, or fails on `fail`. */
  startPost(pathname: string, postBody: unknown): PendingPost;
  post(pathname: string, postBody: unknown, body: unknown): void;
  get(pathname: string, body: unknown): void;
  run(step: ValidatedPlanStep): Promise<Array<{ op: string; status: string }>>;
};
type StepHarnessHooks = {
  onGoto?: (harness: StepHarness) => void;
  onPoll?: (url: string, options?: { timeout?: number }) => Promise<{ ok(): boolean; json(): Promise<unknown> }>;
  onClick?: (path: string, harness: StepHarness) => void;
  onWait?: (path: string, harness: StepHarness) => void | Promise<void>;
  onCount?: (path: string) => number;
};

const STEP_INPUT_VALUES: Record<string, string> = {
  bam_path: "/synthetic/sample.bam",
  cram_path: "/synthetic/sample.cram",
  fastq_r1: "/synthetic/R1.fq",
  fastq_r2: "/synthetic/R2.fq",
  vcf_path: "/synthetic/sample.vcf",
  ref_fasta: "/synthetic/ref.fa",
  extract_region: "20:1-10",
};

function resolveStepParams(params: Record<string, unknown>) {
  return Object.fromEntries(
    Object.entries(params).map(([key, value]) => [
      key,
      typeof value === "string"
        ? value.replace(/\{\{input\.([a-zA-Z0-9_]+)\}\}/g, (_match, name: string) => STEP_INPUT_VALUES[name] ?? "")
        : value,
    ])
  );
}

const nextTurn = () => new Promise<void>((resolve) => setImmediate(resolve));

function createStepHarness(hooks: StepHarnessHooks = {}): StepHarness {
  const baseUrl = "http://127.0.0.1:8787";
  const events = new EventEmitter();
  const writes: StepHarness["writes"] = [];
  const logs: string[] = [];
  let currentUrl = "";
  const emitResponse = (pathname: string, request: FakeStepRequest, body: unknown, ok = true) => {
    events.emit("response", {
      url: () => `${baseUrl}${pathname}`,
      ok: () => ok,
      request: () => request,
      json: () => Promise.resolve(body),
    });
  };
  const startRequest = (method: string, pathname: string, postBody: unknown): FakeStepRequest => {
    const request = {
      url: () => `${baseUrl}${pathname}`,
      method: () => method,
      postDataJSON: () => postBody,
      headers: () => ({}),
    };
    events.emit("request", request);
    return request;
  };
  const locator = (path: string): FakeLocator => ({
    first() {
      return this;
    },
    and() {
      return this;
    },
    nth() {
      return this;
    },
    locator: (query) => locator(`${path} ${query}`),
    getByRole: (role, options = {}) => locator(`${path} role=${role} name=${String(options.name ?? "")}`),
    getByText: (text, options = {}) => locator(`${path} text=${text} exact=${String(options.exact)}`),
    async waitFor() {
      await hooks.onWait?.(path, harness);
      await nextTurn();
    },
    async click() {
      hooks.onClick?.(path, harness);
      await nextTurn();
    },
    fill: (value) => Promise.resolve(void writes.push({ path, value })),
    check: () => Promise.resolve(void writes.push({ path, value: true })),
    uncheck: () => Promise.resolve(void writes.push({ path, value: false })),
    selectOption: (value) => Promise.resolve(void writes.push({ path, value })),
    count: () => Promise.resolve(hooks.onCount?.(path) ?? 1),
    isVisible: () => Promise.resolve(true),
    getAttribute: () => Promise.resolve(null),
    evaluate: (fn) => Promise.resolve(fn({ tagName: "INPUT", scrollWidth: 100, clientWidth: 100 })),
  });
  const page = {
    on: (event: string, listener: (value: unknown) => void) => void events.on(event, listener),
    async goto(target: string) {
      currentUrl = target;
      hooks.onGoto?.(harness);
      await nextTurn();
    },
    url: () => currentUrl,
    getByRole: (role: string, options: { name?: string | RegExp } = {}) =>
      locator(`role=${role} name=${String(options.name ?? "")}`),
    getByLabel: (label: string) => locator(`label=${label}`),
    getByText: (text: string) => locator(`text=${text}`),
    locator,
    waitForTimeout: (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, Math.min(ms, 5))),
    request: {
      get: (url: string, options?: { timeout?: number }) =>
        hooks.onPoll?.(url, options) ??
        Promise.reject(new Error("Status polling is not expected in these regressions")),
    },
  };
  const observer = attachRealApiObserver(page, { baseUrl });
  const harness: StepHarness = {
    writes,
    logs,
    observer,
    startPost(pathname, postBody) {
      const request = startRequest("POST", pathname, postBody);
      return {
        respond: (body, { ok = true } = {}) => emitResponse(pathname, request, body, ok),
        fail: () => void events.emit("requestfailed", request),
      };
    },
    post(pathname, postBody, body) {
      harness.startPost(pathname, postBody).respond(body);
    },
    get(pathname, body) {
      emitResponse(pathname, startRequest("GET", pathname, undefined), body);
    },
    run: (step) =>
      executeBrowserStep(page, step, {
        baseUrl,
        observer,
        resolvedInputs: { values: STEP_INPUT_VALUES, options: {} },
        workspace: "/synthetic",
        outDir: "/synthetic/out",
        log: (message) => void logs.push(message),
      }),
  };
  return harness;
}

function shippedStep(planFile: string, stepId: string): ValidatedPlanStep {
  const { plan } = loadPlanFile(path.join(SHIPPED_PLANS_DIR, planFile));
  const step = plan.steps.find((candidate) => candidate.id === stepId);
  assert.ok(step, `${planFile} has step ${stepId}`);
  return step;
}

const HG19_PLAN = "fresh-install-default-hg19-test-genome.json";

/** Asserts the step fails with `pattern` and that the message does not repeat a request value. */
async function assertRejectsWithoutValue(run: Promise<unknown>, pattern: RegExp, requestValue: string) {
  await assert.rejects(run, (error: unknown) => {
    assert.ok(error instanceof Error);
    assert.match(error.message, pattern);
    assert.ok(!error.message.includes(requestValue), `error message repeats request value ${requestValue}`);
    return true;
  });
}

function startedJob(harness: StepHarness, pathname: string, postBody: unknown, jobId: string) {
  harness.post(pathname, postBody, { job: { id: jobId } });
  harness.get("/api/next/jobs", { jobs: [{ id: jobId, status: "succeeded" }] });
}

test("validatePlan rejects step params that no check-inputs or submit-task action applies", () => {
  for (const actions of [undefined, [{ type: "click", role: "button", name: "Open" }]]) {
    assert.throws(
      () =>
        validatePlan(
          minimalValidPlan({
            steps: [
              {
                id: "unused",
                kind: "task",
                route: "/next/task/convert",
                op: "reads/convert",
                params: { input: "/a" },
                actions,
              },
            ],
          })
        ),
      (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_UNUSED_PARAMS"
    );
  }
  for (const type of ["check-inputs", "submit-task"]) {
    assert.doesNotThrow(() =>
      validatePlan(
        minimalValidPlan({
          steps: [
            {
              id: "used",
              kind: "task",
              route: "/next/task/check",
              op: "inspect",
              params: { input: "/a" },
              actions: [{ type }],
            },
          ],
        })
      )
    );
  }
});

test("validatePlan rejects undeclared preset fields and incomplete task confirmations", () => {
  const withStep = (overrides: Record<string, unknown>) =>
    minimalValidPlan({
      steps: [
        {
          id: "convert",
          kind: "task",
          route: "/next/task/convert?selector=bam",
          op: "reads/convert",
          params: { input: "/a.cram", to: "bam" },
          actions: [{ type: "submit-task" }],
          ...overrides,
        },
      ],
    });
  assert.throws(() => validatePlan(withStep({ presetParams: ["from"] })), /presetParams must list keys declared/);
  assert.throws(
    () => validatePlan(withStep({ actions: [{ type: "submit-task", confirmName: "Run" }] })),
    /task confirmation requires non-empty "dialogName" and "confirmName"/
  );
});

test("validatePlan accepts request expectations only on click and review-consent actions", () => {
  const stepWith = (action: Record<string, unknown>) =>
    minimalValidPlan({
      requiresNetwork: true,
      steps: [
        {
          id: "ref",
          kind: "reference-action",
          requiresNetwork: true,
          route: "/next/references/genomes",
          op: "ref/check",
          actions: [action],
        },
      ],
    });
  const request = { path: "/api/next/references/check", body: { file: "hg19.fa.gz", action: "verify" } };
  const plan = validatePlan(stepWith({ type: "click", role: "button", name: "Verify hg19", request }));
  assert.deepEqual(plan.steps[0]?.actions[0]?.request, request);
  assert.doesNotThrow(() =>
    validatePlan(
      stepWith({
        type: "review-consent",
        triggerName: "Download… for hg19",
        confirmName: "Allow and download",
        request: { path: "/api/next/references/download", body: { kind: "reference", id: "hg19" } },
      })
    )
  );
  for (const [action, message] of [
    [{ type: "check-inputs", request }, /only supported on click and review-consent/],
    [
      { type: "click", role: "button", request: { path: "/api/next/settings", body: { a: 1 } } },
      /request.path must be one of/,
    ],
    [
      { type: "click", role: "button", request: { path: request.path, body: {} } },
      /request.body must be a non-empty object/,
    ],
    [{ type: "click", role: "button", request: { ...request, method: "GET" } }, /Unknown key "method"/],
    [{ type: "click", role: "button", request: { path: request.path, body: { file: "../x" } } }, /path traversal/],
  ] as const) {
    assert.throws(() => validatePlan(stepWith(action)), message);
  }
});

test("executeBrowserStep checks both shipped ref/get downloads against their own approved request", async () => {
  for (const [planFile, stepId, genome] of [
    [HG19_PLAN, "download-hg19", "hg19"],
    ["fresh-install-hs38dh-ladan-microarray.json", "download-hs38dh", "hs38DH"],
  ] as const) {
    const step = shippedStep(planFile, stepId);
    const download = (approved: Record<string, unknown>, response?: unknown) =>
      createStepHarness({
        onClick: (clicked, harness) => {
          if (clicked.includes(`Download… for ${genome}`)) {
            // The review request carries no approval and answers with consent only.
            harness.post("/api/next/references/download", { kind: "reference", id: genome }, { consent: {} });
          } else if (clicked.includes("Allow and download")) {
            if (response) harness.post("/api/next/references/download", approved, response);
            else startedJob(harness, "/api/next/references/download", approved, `${genome}-job`);
          }
        },
      });

    const wrongId = download({ kind: "reference", id: "WRONG-REFERENCE", approval: "synthetic" });
    await assertRejectsWithoutValue(
      wrongId.run(step),
      /POST \/api\/next\/references\/download request does not match this action: field "id" differs/,
      "WRONG-REFERENCE"
    );
    const wrongKind = download({ kind: "ancestry", id: genome, approval: "synthetic" });
    await assertRejectsWithoutValue(wrongKind.run(step), /field "kind" differs/, "ancestry");
    const noJob = download({ kind: "reference", id: genome, approval: "synthetic" }, { installed: true });
    await assert.rejects(
      noJob.run({ ...step, timeoutMs: 100 }),
      /No POST \/api\/next\/references\/download request that started a job was observed/
    );

    const correct = download({ kind: "reference", id: genome, approval: "synthetic", options: {} });
    assert.deepEqual(await correct.run(step), [{ op: "ref/get", status: "succeeded" }]);
    assert.ok(
      correct.logs.includes("Verified 1 POST /api/next/references/download request(s) match all 2 expected fields")
    );
  }
});

test("executeBrowserStep checks each verify-hg19 click against its own ref/check request", async () => {
  const step = shippedStep(HG19_PLAN, "verify-hg19");
  const checks = (bodies: Array<Record<string, unknown>>, lateBody?: Record<string, unknown>) => {
    let clicks = 0;
    return createStepHarness({
      onClick: (clicked, harness) => {
        if (!clicked.includes("role=menuitem")) return;
        const body = bodies[clicks];
        clicks += 1;
        if (body) startedJob(harness, "/api/next/references/check", body, `check-${clicks}`);
      },
      onWait: (waited, harness) => {
        if (lateBody && waited.includes("View job result")) {
          startedJob(harness, "/api/next/references/check", lateBody, "late-check");
          lateBody = undefined;
        }
      },
    });
  };
  const verify = { file: "hg19.fa.gz", action: "verify" };
  const wrongAction = { file: "hg19.fa.gz", action: "index" };

  await assert.rejects(
    checks([{ file: "WRONG.fa.gz", action: "verify" }]).run(step),
    /POST \/api\/next\/references\/check request does not match this action: field "file" differs/
  );
  await assert.rejects(checks([wrongAction]).run(step), /field "action" differs/);
  await assertRejectsWithoutValue(
    checks([verify], { file: "WRONG.fa.gz", action: "verify" }).run(step),
    /sent 1 job request\(s\) that no action verified: POST \/api\/next\/references\/check$/,
    "WRONG.fa.gz"
  );

  const correct = checks([verify]);
  assert.deepEqual(await correct.run(step), [{ op: "ref/check", status: "succeeded" }]);
  assert.equal(
    correct.logs.filter(
      (line) => line === "Verified 1 POST /api/next/references/check request(s) match all 2 expected fields"
    ).length,
    1
  );
});

test("check-inputs verifies each declared estimate field before a submission", async () => {
  for (const id of [
    "realign-and-align-reads",
    "extract-regions-and-subset",
    "call-structural-variants",
    "call-small-freebayes",
  ]) {
    const step = structuredClone(shippedStep(HG19_PLAN, id));
    assert.ok(step.op);
    const op = step.op;
    step.actions = step.actions.filter((action) => action.type === "check-inputs");
    step.assertions = [{ type: "api-op", op, status: "ok" }];
    const expected = resolveStepParams(step.params);
    const checkOnly = (params: Record<string, unknown>) => {
      let autoCheck: PendingPost | undefined;
      return createStepHarness({
        onGoto: (harness) => {
          harness.get(`/v1/ops/${op}`, {});
          // An automatic check started before the controls were filled answers after the click.
          autoCheck = harness.startPost("/v1/estimate", { op, params: {} });
        },
        onClick: (clicked, harness) => {
          if (!clicked.includes("Check inputs")) return;
          autoCheck?.respond({ ready: true });
          harness.post("/v1/estimate", { op, params }, { ready: true });
        },
      });
    };

    const wrong = checkOnly({ ...expected, input: "/synthetic/WRONG" });
    await assertRejectsWithoutValue(
      wrong.run(step),
      new RegExp(`Check inputs request for ${op} does not match the declared params: field "input" differs`),
      "/synthetic/WRONG"
    );
    const editableParams = Object.keys(step.params).filter((key) => !step.presetParams?.includes(key));
    assert.equal(wrong.writes.length, editableParams.length, `${id} applies every editable control`);

    const correct = checkOnly(expected);
    await correct.run(step);
    assert.ok(
      correct.logs.includes(
        `Verified check inputs request for ${op} matches all ${Object.keys(step.params).length} declared params`
      ),
      id
    );
  }
});

function syntheticSubmitStep(actions: ValidatedPlanStep["actions"] = [{ type: "submit-task" }]): ValidatedPlanStep {
  return {
    id: "synthetic-submit",
    title: "Synthetic submission",
    kind: "task",
    route: "/next/task/check",
    op: "qc/coverage",
    dependsOn: [],
    requiresNetwork: false,
    consent: null,
    params: { input: "/synthetic/RIGHT" },
    actions,
    assertions: [
      { type: "heading", name: "Synthetic" },
      { type: "api-op", op: "qc/coverage", status: "succeeded" },
    ],
    timeoutMs: 1_000,
  };
}

function submitCoverage(harness: StepHarness, id: string, input: string) {
  harness.post("/v1/ops/qc/coverage", { input }, { id, status: "succeeded" });
}

test("submit-task verifies every same-op submission from one click in either response order", async () => {
  for (const inputs of [
    ["/synthetic/WRONG", "/synthetic/RIGHT"],
    ["/synthetic/RIGHT", "/synthetic/WRONG"],
  ]) {
    const harness = createStepHarness({
      onClick: (_clicked, h) => inputs.forEach((input, index) => submitCoverage(h, `sibling-${index}`, input)),
    });
    await assert.rejects(
      harness.run(syntheticSubmitStep()),
      /parameter "input": expected "\/synthetic\/RIGHT", got "\/synthetic\/WRONG"/
    );
  }
  const both = createStepHarness({
    onClick: (_clicked, h) => ["a", "b"].forEach((id) => submitCoverage(h, id, "/synthetic/RIGHT")),
  });
  await both.run(syntheticSubmitStep());
  assert.equal(both.logs.filter((line) => line.startsWith("Verified submitted payload for qc/coverage")).length, 2);
});

test("submit-task checks each delayed submission against its own response and rejects late siblings", async () => {
  const twoSubmits = syntheticSubmitStep([{ type: "submit-task" }, { type: "submit-task" }]);
  const delayedSecond = (secondInput: string | null) => {
    let clicks = 0;
    return createStepHarness({
      onClick: (_clicked, harness) => {
        clicks += 1;
        if (clicks === 1) return submitCoverage(harness, "first", "/synthetic/RIGHT");
        if (secondInput === null) return;
        const second = harness.startPost("/v1/ops/qc/coverage", { input: secondInput });
        setTimeout(() => second.respond({ id: "second", status: "succeeded" }), 20);
      },
    });
  };
  await assert.rejects(delayedSecond("/synthetic/WRONG").run(twoSubmits), /got "\/synthetic\/WRONG"/);
  await assert.rejects(
    delayedSecond(null).run({ ...twoSubmits, timeoutMs: 100 }),
    /No POST \/v1\/ops\/qc\/coverage submission was observed for this action within 100ms/
  );
  const delayedRight = delayedSecond("/synthetic/RIGHT");
  await delayedRight.run(twoSubmits);
  assert.equal(delayedRight.logs.filter((line) => line.startsWith("Verified submitted payload")).length, 2);

  // A sibling that answers only after its click was verified still fails the step.
  let late = true;
  const lateSibling = createStepHarness({
    onClick: (_clicked, harness) => submitCoverage(harness, "first", "/synthetic/RIGHT"),
    onWait: (waited, harness) => {
      if (late && waited.includes("role=heading")) {
        late = false;
        submitCoverage(harness, "late", "/synthetic/WRONG");
      }
    },
  });
  await assertRejectsWithoutValue(
    lateSibling.run(syntheticSubmitStep()),
    /sent 1 job request\(s\) that no action verified: POST \/v1\/ops\/qc\/coverage \(field "input" differs\)$/,
    "/synthetic/WRONG"
  );

  // A job request started during assertions and never answered fails once the bounded wait ends.
  let unanswered = true;
  const pendingAtEnd = createStepHarness({
    onClick: (_clicked, harness) => submitCoverage(harness, "first", "/synthetic/RIGHT"),
    onWait: (waited, harness) => {
      if (unanswered && waited.includes("role=heading")) {
        unanswered = false;
        harness.startPost("/v1/ops/qc/coverage", { input: "/synthetic/RIGHT" });
      }
    },
  });
  await assert.rejects(
    pendingAtEnd.run({ ...syntheticSubmitStep(), timeoutMs: 100 }),
    /sent 1 job request\(s\) that no action verified: POST \/v1\/ops\/qc\/coverage \(no response\)$/
  );
});

test("submit-task does not pass while a same-op sibling from its click is unanswered", async () => {
  // Both requests start at the click; only the first answers right away.
  const siblings = (second: (pending: PendingPost) => void) =>
    createStepHarness({
      onClick: (_clicked, harness) => {
        const first = harness.startPost("/v1/ops/qc/coverage", { input: "/synthetic/RIGHT" });
        const pending = harness.startPost("/v1/ops/qc/coverage", { input: "/synthetic/WRONG" });
        first.respond({ id: "first", status: "succeeded" });
        second(pending);
      },
    });

  await assert.rejects(
    siblings(() => {}).run({ ...syntheticSubmitStep(), timeoutMs: 100 }),
    /1 POST \/v1\/ops\/qc\/coverage request\(s\) sent by this action got no response within 100ms/
  );
  const delayedWrong = siblings((pending) => {
    setTimeout(() => pending.respond({ id: "second", status: "succeeded" }), 20);
  });
  await assert.rejects(delayedWrong.run(syntheticSubmitStep()), /got "\/synthetic\/WRONG"/);

  // A sibling that failed or was refused started no job and does not hold the step.
  for (const settle of [
    (pending: PendingPost) => pending.fail(),
    (pending: PendingPost) => pending.respond({}, { ok: false }),
  ]) {
    const harness = siblings((pending) => setTimeout(settle, 20, pending));
    await harness.run(syntheticSubmitStep());
    assert.equal(harness.logs.filter((line) => line.startsWith("Verified submitted payload")).length, 1);
  }

  const delayedRight = createStepHarness({
    onClick: (_clicked, harness) => {
      const first = harness.startPost("/v1/ops/qc/coverage", { input: "/synthetic/RIGHT" });
      const second = harness.startPost("/v1/ops/qc/coverage", { input: "/synthetic/RIGHT" });
      first.respond({ id: "first", status: "succeeded" });
      setTimeout(() => second.respond({ id: "second", status: "succeeded" }), 20);
    },
  });
  await delayedRight.run(syntheticSubmitStep());
  assert.equal(delayedRight.logs.filter((line) => line.startsWith("Verified submitted payload")).length, 2);
});

test("a verify-hg19 click does not pass while its sibling ref/check request is unanswered", async () => {
  const step = shippedStep(HG19_PLAN, "verify-hg19");
  const verify = { file: "hg19.fa.gz", action: "verify" };
  const firstClickSiblings = (second: (pending: PendingPost) => void) => {
    let clicks = 0;
    return createStepHarness({
      onClick: (clicked, harness) => {
        if (!clicked.includes("role=menuitem")) return;
        clicks += 1;
        if (clicks === 1) {
          const pending = harness.startPost("/api/next/references/check", { file: "WRONG.fa.gz", action: "verify" });
          startedJob(harness, "/api/next/references/check", verify, "check-1");
          second(pending);
        } else {
          startedJob(harness, "/api/next/references/check", { file: "hg19.fa.gz", action: "count-ns" }, "check-2");
        }
      },
    });
  };
  await assert.rejects(
    firstClickSiblings(() => {}).run({ ...step, timeoutMs: 100 }),
    /1 POST \/api\/next\/references\/check request\(s\) sent by this action got no response within 100ms/
  );
  await assertRejectsWithoutValue(
    firstClickSiblings((pending) => setTimeout(() => pending.respond({ job: { id: "late-1" } }), 20)).run(step),
    /POST \/api\/next\/references\/check request does not match this action: field "file" differs/,
    "WRONG.fa.gz"
  );
});

test("real API observer keeps responses to earlier-step requests out of the next step's requests and statuses", async () => {
  const harness = createStepHarness();
  const { observer } = harness;
  observer.clearStepOps();
  const previousCheck = harness.startPost("/api/next/references/check", { file: "old.fa.gz", action: "verify" });
  const previousSubmit = harness.startPost("/v1/ops/qc/coverage", { input: "/old" });
  const previousDownload = harness.startPost("/api/next/references/download", {
    kind: "reference",
    id: "hg19",
    approval: "old",
  });
  observer.clearStepOps();
  const boundary = observer.getRequestBoundary();
  previousCheck.respond({ job: { id: "old-check" } });
  previousSubmit.respond({ id: "old-coverage", status: "succeeded" });
  previousDownload.respond({ job: { id: "old-download" } });
  harness.post("/v1/estimate", { op: "inspect", params: { input: "/a" } }, { ready: true });
  await nextTurn();
  assert.deepEqual(
    observer.getRequestsSince(boundary).map(({ kind, op, payload }) => ({ kind, op, payload })),
    [{ kind: "estimate", op: "inspect", payload: { input: "/a" } }]
  );
  assert.deepEqual([...observer.getObservedOps()], []);

  // This step's own submission still counts.
  harness.post("/v1/ops/qc/coverage", { input: "/new" }, { id: "new-coverage", status: "succeeded" });
  await nextTurn();
  assert.deepEqual([...observer.getObservedOps()], [["qc/coverage", "succeeded"]]);
  observer.clearStepOps();
  assert.deepEqual(observer.getRequestsSince(0), []);
});

test("mock bridge records submissions, estimates and reference requests per step", async () => {
  type FakeRoute = {
    request(): { url(): string; postDataJSON(): unknown; method(): string; headers(): Record<string, string> };
    fulfill(response: { status?: number; json?: unknown }): Promise<void>;
  };
  const baseUrl = "http://127.0.0.1:8789";
  const routes = new Map<unknown, (route: FakeRoute) => unknown>();
  const fakePage = {
    once() {},
    addInitScript: () => Promise.resolve(),
    route(pattern: unknown, handler: (route: FakeRoute) => unknown) {
      routes.set(pattern, handler);
      return Promise.resolve();
    },
  };
  const bridge = await attachMockDesktopBridge(fakePage, {
    baseUrl,
    allowNetwork: false,
    workspace: "/fixture",
    log: () => {},
  });
  const post = async (pattern: string, pathname: string, postBody: unknown) => {
    const handler = routes.get(`${baseUrl}${pattern}`);
    assert.ok(handler, `route ${pattern} registered`);
    await handler({
      request: () => ({
        url: () => `${baseUrl}${pathname}`,
        postDataJSON: () => postBody,
        method: () => "POST",
        headers: () => ({}),
      }),
      fulfill: () => Promise.resolve(),
    });
  };

  bridge.clearStepOps();
  const boundary = bridge.getRequestBoundary();
  await post("/api/next/references/download", "/api/next/references/download", { kind: "reference", id: "hg19" });
  await post("/api/next/references/download", "/api/next/references/download", {
    kind: "reference",
    id: "hg19",
    approval: "fixture",
  });
  await post("/api/next/references/check", "/api/next/references/check", { file: "hg19.fa.gz", action: "verify" });
  await post("/v1/**", "/v1/estimate", { op: "inspect", params: { input: "/a" } });
  await post("/v1/**", "/v1/ops/inspect", { input: "/a" });
  const records = bridge.getRequestsSince(boundary);
  assert.deepEqual(
    records.map(({ kind, path: requestPath, op, payload, settled }) => ({ kind, requestPath, op, payload, settled })),
    [
      {
        kind: "reference",
        requestPath: "/api/next/references/download",
        op: undefined,
        payload: { kind: "reference", id: "hg19" },
        settled: true,
      },
      {
        kind: "reference",
        requestPath: "/api/next/references/download",
        op: undefined,
        payload: { kind: "reference", id: "hg19", approval: "fixture" },
        settled: true,
      },
      {
        kind: "reference",
        requestPath: "/api/next/references/check",
        op: undefined,
        payload: { file: "hg19.fa.gz", action: "verify" },
        settled: true,
      },
      { kind: "estimate", requestPath: "/v1/estimate", op: "inspect", payload: { input: "/a" }, settled: true },
      { kind: "operation", requestPath: "/v1/ops/inspect", op: "inspect", payload: { input: "/a" }, settled: true },
    ]
  );
  assert.deepEqual(
    records.map((record) => Boolean(record.jobId)),
    [false, true, true, false, true]
  );
  assert.deepEqual(
    records.map((record) => record.sequence),
    [boundary + 1, boundary + 2, boundary + 3, boundary + 4, boundary + 5]
  );
  bridge.clearStepOps();
  assert.deepEqual(bridge.getRequestsSince(0), []);
  assert.equal(bridge.getRequestBoundary(), boundary + 5);
});

test("download declarations cannot bypass offline network flags", () => {
  const raw = JSON.parse(readFileSync(path.join(SHIPPED_PLANS_DIR, "aadr-2m-opt-in.json"), "utf8")) as {
    requiresNetwork?: boolean;
    steps: { consent?: unknown; requiresNetwork?: boolean }[];
  };
  for (const field of ["plan", "step", "both"]) {
    const candidate = structuredClone(raw);
    if (field !== "step") delete candidate.requiresNetwork;
    if (field !== "plan") {
      for (const step of candidate.steps) delete step.requiresNetwork;
    }
    assert.throws(() => validatePlan(candidate), /declares a download.*requiresNetwork/);
  }
  const requestOnly = structuredClone(raw);
  for (const step of requestOnly.steps) {
    delete step.consent;
    delete step.requiresNetwork;
  }
  assert.throws(() => validatePlan(requestOnly), /declares a download.*requiresNetwork/);
});

test("offline real execution refuses a network-capable attached server before contacting it", async () => {
  let launches = 0;
  await assert.rejects(
    runTestPlan({
      planPath: path.join(SHIPPED_PLANS_DIR, "post-v063-mini-opt-in.json"),
      mode: "real",
      url: "http://127.0.0.1:8787",
      _deps: {
        startServer: () => {
          launches++;
          throw new Error("must not contact server");
        },
      },
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_REAL_OFFLINE_UNSUPPORTED"
  );
  assert.equal(launches, 0);
});

test("self-spawned real download scenarios reject deferred desktop consent before launch", async () => {
  let launches = 0;
  await assert.rejects(
    runTestPlan({
      planPath: path.join(SHIPPED_PLANS_DIR, HG19_PLAN),
      mode: "real",
      allowNetwork: true,
      overrides: HG19_TRIO_OVERRIDES,
      _deps: {
        startServer: () => {
          launches++;
          throw new Error("must not spawn");
        },
      },
    }),
    (error: unknown) =>
      error instanceof PlanValidationError &&
      error.code === "ERR_REAL_NETWORK_SETUP_UNSUPPORTED" &&
      error.message.includes("--desktop-url")
  );
  assert.equal(launches, 0);
});

test("job-result declarations require an operation and all fixtures verify submitted results", () => {
  assert.throws(
    () =>
      validatePlan(
        minimalValidPlan({
          steps: [{ id: "jobs", kind: "navigate", route: "/next/jobs", assertions: [{ type: "job-result" }] }],
        })
      ),
    /job-result assertion requires a valid operation/
  );
  for (const planPath of listShippedPlanPaths()) {
    const { plan } = loadPlanFile(planPath);
    const verification = plan.steps.at(-1);
    assert.ok(verification);
    assert.ok(verification.assertions.some((item) => item.type === "job-result"));
    for (const assertion of verification.assertions.filter((item) => item.type === "job-result")) {
      assert.ok(
        plan.steps.some(
          (step) =>
            step.op === assertion.op &&
            step.assertions.some((item) => item.type === "api-op" && item.status === "succeeded")
        )
      );
    }
  }
});

test("real observer retains the last submitted job ID across Jobs navigation", async () => {
  const { observer, emitResponse } = createFakeRealObserverPage();
  emitResponse("POST", "/v1/ops/qc/multiqc", { id: "first", status: "succeeded" });
  await settleObserver();
  observer.clearStepOps();
  emitResponse("POST", "/v1/ops/qc/multiqc", { id: "last", status: "succeeded" });
  await settleObserver();
  observer.clearStepOps();
  assert.equal(observer.getLastSubmittedJobId?.("qc/multiqc"), "last");
  assert.equal(observer.getLastSubmittedJobId?.("inspect"), null);
});

for (const { pathname, op, payload, receipt } of [
  {
    pathname: "/v1/ops/qc/multiqc",
    op: "qc/multiqc",
    payload: { reports: "/reports" },
    receipt: (id: string) => ({ id, status: "succeeded" }),
  },
  {
    pathname: "/api/next/references/check",
    op: "ref/check",
    payload: { file: "hg19.fa.gz", action: "verify" },
    receipt: (id: string) => ({ job: { id } }),
  },
  {
    pathname: "/api/next/references/download",
    op: "ref/get",
    payload: { kind: "reference", id: "hg19", approval: "fixture" },
    receipt: (id: string) => ({ job: { id } }),
  },
]) {
  test(`real observer selects the last request-start receipt despite reversed responses: ${pathname}`, async () => {
    const harness = createStepHarness();
    const { observer } = harness;
    const a = harness.startPost(pathname, payload);
    const b = harness.startPost(pathname, payload);
    b.respond(receipt("job-b"));
    await nextTurn();
    a.respond(receipt("job-a"));
    await nextTurn();
    observer.clearStepOps();
    assert.equal(observer.getLastSubmittedJobId?.(op), "job-b");
  });

  test(`real observer preserves ID-less receipt semantics despite reversed responses: ${pathname}`, async () => {
    const harness = createStepHarness();
    const { observer } = harness;
    const a = harness.startPost(pathname, payload);
    const b = harness.startPost(pathname, payload);
    b.respond({});
    await nextTurn();
    a.respond(receipt("job-a"));
    await nextTurn();
    observer.clearStepOps();
    // Download responses without a job are consent/status responses, not submissions.
    assert.equal(observer.getLastSubmittedJobId?.(op), pathname.endsWith("/download") ? "job-a" : null);
  });
}

test("real-mode validation rejects a download with missing step network declaration before contacting the server", async (t) => {
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await mkdir(outRoot, { recursive: true });
  const dir = await mkdtemp(path.join(outRoot, "unit-download-declaration-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const planPath = path.join(dir, "missing-network.json");
  await writeFile(
    planPath,
    JSON.stringify(
      minimalValidPlan({
        requiresNetwork: true,
        steps: [
          {
            id: "download",
            kind: "reference-action",
            route: "/next/references/genomes",
            consent: { kind: "download" },
          },
        ],
      })
    )
  );
  let contacted = false;
  await assert.rejects(
    runTestPlan({
      planPath,
      allowedRoot: dir,
      mode: "real",
      url: "http://127.0.0.1:8787",
      allowNetwork: true,
      _deps: {
        startServer: () => {
          contacted = true;
          throw new Error("must not contact server");
        },
      },
    }),
    (error: unknown) => error instanceof PlanValidationError && error.code === "ERR_DOWNLOAD_NETWORK_DECLARATION"
  );
  assert.equal(contacted, false);
});

test("nested request expectations compare JSON structurally and preserve scalar normalization", () => {
  const expected = {
    options: { nested: { retries: 2, enabled: true }, mirrors: [{ url: "https://example.test/a", tags: ["a", "b"] }] },
  };
  const actual = {
    options: { mirrors: [{ tags: ["a", "b"], url: "https://example.test/a" }], nested: { enabled: true, retries: 2 } },
  };
  assert.doesNotThrow(() => assertSubmittedPayloadMatches("ref/get", expected, actual));
  assert.doesNotThrow(() =>
    assertSubmittedPayloadMatches("inspect", { threads: 2, files: ["a", "b"] }, { threads: "2", files: "a,b" })
  );
  assert.doesNotThrow(() =>
    assertSubmittedPayloadMatches("inspect", { regions: [{ start: 1 }] }, { regions: [{ start: 1 }] })
  );
  for (const options of [
    { ...actual.options, nested: { enabled: true, retries: 3 } },
    { ...actual.options, mirrors: [{ url: "https://example.test/a", tags: ["b", "a"] }] },
    { ...actual.options, extra: true },
  ]) {
    assert.throws(() => assertSubmittedPayloadMatches("ref/get", expected, { options }), /parameter "options"/);
  }
  assert.throws(
    () => assertSubmittedPayloadMatches("inspect", { regions: [{ start: 1 }] }, { regions: [{ start: 2 }] }),
    /parameter "regions"/
  );
});

test("download request verification accepts matching nested options and rejects nested drift", async () => {
  const original = shippedStep(HG19_PLAN, "download-hg19");
  const step = structuredClone(original);
  const request = step.actions.find((action) => action.request)?.request;
  assert.ok(request);
  request.body.options = { mirrors: [{ name: "primary", enabled: true }] };
  const harnessFor = (enabled: boolean) =>
    createStepHarness({
      onClick: (clicked, harness) => {
        if (clicked.includes("Allow and download"))
          startedJob(
            harness,
            "/api/next/references/download",
            {
              kind: "reference",
              id: "hg19",
              approval: "fixture",
              options: { mirrors: [{ enabled, name: "primary" }] },
            },
            "download-job"
          );
      },
    });
  await harnessFor(true).run(step);
  await assert.rejects(harnessFor(false).run(step), /field "options" differs/);
});

test("submit-task alone waits for a delayed generic form before applying params and clicking Run", async () => {
  let formMounted = false;
  const harness = createStepHarness({
    onCount: () => (formMounted ? 1 : 0),
    onWait: async (target) => {
      if (target.includes('button[data-kind="primary"]')) {
        await nextTurn();
        formMounted = true;
      }
    },
    onClick: (_clicked, h) => {
      assert.equal(formMounted, true, "Run must wait for the lazy form to mount");
      const value = h.writes.find((write) => write.path.includes("tool-field-input"))?.value;
      assert.equal(value, "/synthetic/RIGHT", "the declared input must be filled before submission");
      assert.equal(h.writes.find((write) => write.path.includes("tool-field-threads"))?.value, "3");
      h.post("/v1/ops/qc/coverage", { input: value, threads: "3" }, { id: "generic-job", status: "succeeded" });
    },
  });
  const step = syntheticSubmitStep();
  step.params.threads = 3;
  assert.deepEqual(await harness.run(step), [{ op: "qc/coverage", status: "succeeded" }]);
  assert.ok(harness.logs.includes("Verified submitted payload for qc/coverage matches all 2 declared params"));
});

test("submit-task preserves generic params already applied by Check inputs", async () => {
  const harness = createStepHarness({
    onClick: (clicked, h) => {
      if (clicked.includes("Check inputs"))
        h.post("/v1/estimate", { op: "qc/coverage", params: { input: "/synthetic/RIGHT" } }, { ready: true });
      else submitCoverage(h, "checked-job", "/synthetic/RIGHT");
    },
  });
  await harness.run(syntheticSubmitStep([{ type: "check-inputs" }, { type: "submit-task" }]));
  assert.deepEqual(
    harness.writes.map(({ value }) => value),
    ["/synthetic/RIGHT"],
    "do not invalidate preflight by refilling checked controls"
  );
});

test("#3159: startup abort shares a single termination sequence", async () => {
  const controller = new AbortController();
  const child = Object.assign(new EventEmitter(), {
    exitCode: null as number | null,
    signalCode: null as string | null,
    stdout: new EventEmitter(),
    stderr: new EventEmitter(),
  });
  const signals: string[] = [];
  const pending = waitForChildStartup(child, {
    signal: controller.signal,
    waitForReady: () => {
      queueMicrotask(() => controller.abort());
    },
    stopChild: (_child: unknown, signal = "SIGTERM") => {
      signals.push(signal);
      setImmediate(() => {
        child.signalCode = signal;
        child.emit("exit", null, signal);
      });
    },
  });
  await assert.rejects(pending, /Aborted/);
  assert.deepEqual(signals, ["SIGTERM"]);
});

test("#3159: existing server readiness rejects HTTP errors and redirects", async () => {
  for (const status of [301, 404, 503]) {
    let cancelled = false;
    await assert.rejects(
      startRealServer({
        url: "http://127.0.0.1:8787",
        workspaceDir: "/unused",
        _deps: {
          fetchImpl: () =>
            Promise.resolve(
              new Response(
                new ReadableStream({
                  cancel() {
                    cancelled = true;
                  },
                }),
                { status }
              )
            ),
        },
      }),
      /Could not reach real desktop server/
    );
    assert.equal(cancelled, true);
  }
});

test("#3159: numeric payload assertions reject coercible non-numeric values", () => {
  for (const actual of [null, false, [], "", " ", true, [1]]) {
    assert.throws(
      () => assertSubmittedPayloadMatches("inspect", { threads: Number(actual) }, { threads: actual }),
      /parameter "threads"/
    );
  }
  assert.doesNotThrow(() => assertSubmittedPayloadMatches("inspect", { threads: 2 }, { threads: "2" }));
});

test("#3159: guided microarray preserves preset parameters", async () => {
  const step = syntheticSubmitStep();
  step.op = "microarray/make";
  step.route = "/next/task/microarray";
  step.params = { input: "/preset.bam" };
  step.presetParams = ["input"];
  step.assertions = [];
  const harness = createStepHarness({
    onClick: (_clicked, h) => {
      h.post("/v1/ops/microarray/make", step.params, { id: "preset-job", status: "succeeded" });
    },
  });
  await harness.run(step);
  assert.deepEqual(harness.writes, []);
});

test("#3159: consent action propagates dialog dismissal failure", async () => {
  let dialogWaits = 0;
  const harness = createStepHarness({
    onWait: (target) => {
      if (target === "role=dialog name=" && ++dialogWaits === 2) throw new Error("dialog still visible");
    },
  });
  const step = syntheticSubmitStep([{ type: "review-consent", triggerName: "Review", confirmName: "Confirm" }]);
  step.params = {};
  step.assertions = [];
  await assert.rejects(harness.run(step), /dialog still visible/);
});

test("#3159: check-inputs uses the declared buttonName", async () => {
  const harness = createStepHarness({
    onClick: (target, h) => {
      assert.ok(target.includes("Validate sample"), target);
      h.post("/v1/estimate", { op: "qc/coverage", params: { input: "/synthetic/RIGHT" } }, { ready: true });
    },
  });
  const step = syntheticSubmitStep([{ type: "check-inputs", buttonName: "Validate sample" }]);
  step.assertions = [];
  await harness.run(step);
});

test("#3159: required overrides must be accepted by the runtime allowlist", () => {
  assert.throws(
    () =>
      validatePlan(
        minimalValidPlan({
          inputs: { values: { sample: "/fixture.bam" } },
          overrides: { allowed: ["other"], required: ["sample"] },
        })
      ),
    /Required override "sample"/
  );
  const plan = validatePlan(
    minimalValidPlan({
      inputs: { values: { sample: "/fixture.bam" } },
      overrides: { required: ["sample"] },
    })
  );
  assert.doesNotThrow(() => resolvePlanInputs(plan, { sample: "/real.bam" }));
});

test("#3159: real job polling spends only the assertion's remaining deadline", async (t) => {
  const events = new EventEmitter();
  let now = 1_000;
  const timeouts: Array<number | undefined> = [];
  const observer = attachRealApiObserver(
    {
      on: (name, handler) => {
        events.on(name, handler);
      },
      request: {
        get(_url: string, options?: { timeout?: number }) {
          timeouts.push(options?.timeout);
          now += options?.timeout ?? 30_000;
          return Promise.reject(new Error("request timed out"));
        },
      },
    },
    { baseUrl: "http://127.0.0.1:8787" }
  );
  observer.clearStepOps();
  events.emit("response", {
    url: () => "http://127.0.0.1:8787/v1/ops/inspect",
    ok: () => true,
    request: () => ({ method: () => "POST", postDataJSON: () => ({}), headers: () => ({}) }),
    json: () => Promise.resolve({ id: "slow-job", status: "running" }),
  });
  await nextTurn();
  t.mock.method(Date, "now", () => now);
  await assert.rejects(
    assertApiOpStatus({
      op: "inspect",
      expected: "succeeded",
      observer,
      timeoutMs: 40,
      wait: (ms: number) => {
        now += ms;
        return Promise.resolve();
      },
    }),
    /Expected operation/
  );
  assert.deepEqual(timeouts, [40]);
  assert.equal(now, 1_040);
});

test("#3159: job-result checks the exact submitted job across navigation", async () => {
  for (const status of ["failed", "cancelled", "interrupted", "succeeded"]) {
    const harness = createStepHarness({
      onGoto(h) {
        h.get("/v1/jobs", {
          jobs: [
            { id: "older", status: "succeeded" },
            { id: "latest", status },
          ],
        });
      },
    });
    harness.post("/v1/ops/inspect", {}, { id: "older", status: "succeeded" });
    harness.post("/v1/ops/inspect", {}, { id: "latest", status: "running" });
    await nextTurn();
    const step = validatePlan(
      minimalValidPlan({
        steps: [
          {
            id: "jobs",
            kind: "navigate",
            route: "/next/jobs",
            timeoutMs: 1000,
            assertions: [{ type: "job-result", op: "inspect", status: "succeeded" }],
          },
        ],
      })
    ).steps[0];
    assert.ok(step);
    if (status === "succeeded") await harness.run(step);
    else await assert.rejects(harness.run(step), new RegExp(`latest.*${status}`));
  }
});

test("#3159: job-result polls only the recorded job after step state is cleared", async () => {
  for (const status of ["failed", "succeeded"]) {
    const polled: string[] = [];
    const harness = createStepHarness({
      onPoll(url, options) {
        polled.push(url);
        assert.ok(options?.timeout && options.timeout <= 1000);
        return Promise.resolve({ ok: () => true, json: () => Promise.resolve({ id: "latest", status }) });
      },
    });
    harness.post("/v1/ops/inspect", {}, { id: "older", status: "succeeded" });
    harness.post("/v1/ops/inspect", {}, { id: "latest", status: "running" });
    await nextTurn();
    const step = validatePlan(
      minimalValidPlan({
        steps: [
          {
            id: "jobs",
            kind: "navigate",
            route: "/next/jobs",
            timeoutMs: 1000,
            assertions: [{ type: "job-result", op: "inspect", status: "succeeded" }],
          },
        ],
      })
    ).steps[0];
    assert.ok(step);
    if (status === "succeeded") await harness.run(step);
    else await assert.rejects(harness.run(step), /latest.*failed/);
    assert.deepEqual(polled, ["http://127.0.0.1:8787/v1/jobs/latest"]);
  }
});

test("validatePlan permits a nonempty region only on text assertions", () => {
  const validateAssertion = (assertion: Record<string, unknown>) =>
    validatePlan(
      minimalValidPlan({
        steps: [{ id: "inventory", kind: "navigate", route: "/next/references/examples", assertions: [assertion] }],
      })
    ).steps[0]?.assertions[0];
  const scoped = { type: "text", region: "Small test genome", text: "Installed", exact: true };
  assert.deepEqual(validateAssertion(scoped), scoped);
  assert.deepEqual(validateAssertion({ type: "text", text: "Installed" }), { type: "text", text: "Installed" });
  for (const region of ["", "  ", 1, null]) {
    assert.throws(() => validateAssertion({ ...scoped, region }), /region.*non-empty string/);
  }
  assert.throws(
    () => validateAssertion({ type: "heading", name: "Datasets", region: "Small test genome" }),
    /region.*text/
  );
});

test("executeBrowserStep scopes inventory text to the named region", async () => {
  const waits: string[] = [];
  const harness = createStepHarness({
    onWait: (path) => {
      waits.push(path);
    },
  });
  const step = validatePlan(
    minimalValidPlan({
      steps: [
        {
          id: "inventory",
          kind: "navigate",
          route: "/next/references/examples",
          assertions: [
            { type: "text", region: "Small test genome", text: "Installed", exact: true },
            { type: "text", text: "Datasets" },
          ],
        },
      ],
    })
  ).steps[0];
  assert.ok(step);
  await harness.run(step);
  assert.deepEqual(waits, [
    "role=main name=",
    "role=region name=Small test genome text=Installed exact=true",
    "text=Datasets",
  ]);
});

for (const exact of [undefined, false, true]) {
  test(`URL assertions ${exact === true ? "reject" : "accept"} a partial query match with exact=${exact}`, async () => {
    const harness = createStepHarness();
    const step = validatePlan(
      minimalValidPlan({
        steps: [
          {
            id: "check-selector",
            kind: "navigate",
            route: "/next/task/check?tool=coverage-sample",
            assertions: [{ type: "url", pattern: "/next/task/check?tool=coverage", exact }],
          },
        ],
      })
    ).steps[0];
    assert.ok(step);
    if (exact) {
      await assert.rejects(harness.run(step), /URL assertion failed/);
    } else {
      await harness.run(step);
      assert.ok(harness.logs.some((line) => line.startsWith("Assert url:")));
    }
  });
}
