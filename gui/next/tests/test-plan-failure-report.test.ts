import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer, type Socket } from "node:net";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import type { PlanReport, RunPlanDeps } from "../scripts/run-test-plan.mjs";
import { runAllTestPlans, runTestPlan, startRealServer } from "../scripts/run-test-plan.mjs";
import { PLAN_SCHEMA_VERSION, REPO_ROOT } from "../scripts/test-plan-schema.mjs";

const RUNNER_SCRIPT = fileURLToPath(new URL("../scripts/run-test-plan.mjs", import.meta.url));

function syntheticPlan(id: string) {
  return {
    schemaVersion: PLAN_SCHEMA_VERSION,
    id,
    title: `Synthetic startup failure plan ${id}`,
    steps: [
      { id: "open-jobs", kind: "navigate", route: "/next/jobs", assertions: [{ type: "heading", name: "Jobs" }] },
      {
        id: "reopen-jobs",
        kind: "navigate",
        route: "/next/jobs",
        dependsOn: ["open-jobs"],
        assertions: [{ type: "heading", name: "Jobs" }],
      },
      { id: "open-jobs-again", kind: "navigate", route: "/next/jobs", assertions: [{ type: "heading", name: "Jobs" }] },
    ],
  };
}

async function makeFixtureDir(t: test.TestContext, label: string) {
  const outRoot = path.join(REPO_ROOT, "out", "next-test-plans");
  await mkdir(outRoot, { recursive: true });
  const tempDir = await mkdtemp(path.join(outRoot, `unit-failure-report-${label}-`));
  t.after(async () => {
    await rm(tempDir, { recursive: true, force: true });
  });
  const plansDir = path.join(tempDir, "plans");
  await mkdir(plansDir, { recursive: true });
  for (const id of ["synthetic-a", "synthetic-b"]) {
    await writeFile(path.join(plansDir, `${id}.json`), `${JSON.stringify(syntheticPlan(id), null, 2)}\n`, "utf8");
  }
  return { tempDir, plansDir, planPath: path.join(plansDir, "synthetic-a.json") };
}

type CleanupCounts = { serverStopped: number; browserClosed: number; contextClosed: number; pageClosed: number };

function fakeStartupDeps(
  counts: CleanupCounts,
  failures: { server?: Error; browser?: Error; observer?: Error },
  executedSteps: string[]
): RunPlanDeps {
  return {
    startServer: () =>
      failures.server
        ? Promise.reject(failures.server)
        : Promise.resolve({
            url: "http://127.0.0.1:41901",
            stop: () => {
              counts.serverStopped += 1;
              return Promise.resolve();
            },
          }),
    launchBrowser: () =>
      failures.browser
        ? Promise.reject(failures.browser)
        : Promise.resolve({
            newContext: () =>
              Promise.resolve({
                newPage: () =>
                  Promise.resolve({
                    close: () => {
                      counts.pageClosed += 1;
                      return Promise.resolve();
                    },
                  }),
                close: () => {
                  counts.contextClosed += 1;
                  return Promise.resolve();
                },
              }),
            close: () => {
              counts.browserClosed += 1;
              return Promise.resolve();
            },
          }),
    attachObserver: () => {
      if (failures.observer) throw failures.observer;
      return {
        getExternalRequestsBlocked: () => 0,
        getObservedOps: () => new Map(),
        clearStepOps: () => {},
      };
    },
    executeStep: (_page, step) => {
      executedSteps.push(step.id);
      return Promise.resolve([]);
    },
  };
}

function assertAllStepsSkipped(report: PlanReport, expectedCode: string) {
  assert.equal(report.steps.length, report.summary.total);
  assert.deepEqual(
    report.steps.map((step) => step.id),
    ["open-jobs", "reopen-jobs", "open-jobs-again"]
  );
  assert.deepEqual(report.summary, { total: 3, passed: 0, failed: 0, skipped: 3, planned: 0 });
  for (const step of report.steps) {
    assert.equal(step.status, "skipped");
    assert.equal(step.durationMs, 0);
    assert.deepEqual(step.observedOps, []);
    assert.equal(step.error?.code, expectedCode);
  }
}

test("runTestPlan reports a pre-step server startup failure with every step skipped", async (t) => {
  const { tempDir, planPath } = await makeFixtureDir(t, "server");
  const counts = { serverStopped: 0, browserClosed: 0, contextClosed: 0, pageClosed: 0 };
  const executedSteps: string[] = [];

  const outcome = await runTestPlan({
    planPath,
    mode: "mock",
    outDir: path.join(tempDir, "run"),
    _deps: fakeStartupDeps(counts, { server: new Error("synthetic port already in use") }, executedSteps),
  });

  assert.equal(outcome.report.status, "failed");
  assert.equal(outcome.report.error?.code, "ERR_RUN_STARTUP_FAILED");
  assert.match(outcome.report.error?.message ?? "", /test server/);
  assert.match(outcome.report.error?.message ?? "", /synthetic port already in use/);
  assertAllStepsSkipped(outcome.report, "ERR_STEP_SKIPPED");
  for (const step of outcome.report.steps) {
    assert.match(step.error?.message ?? "", /synthetic port already in use/);
  }
  assert.deepEqual(executedSteps, []);
  assert.equal(counts.browserClosed, 0);

  assert.ok(outcome.reportPath);
  assert.ok(outcome.reportPath.startsWith(path.join(tempDir, "run")));
  const diskReport = JSON.parse(await readFile(outcome.reportPath, "utf8")) as PlanReport;
  assert.deepEqual(diskReport.summary, outcome.report.summary);
  assert.equal(diskReport.steps.length, 3);
});

test("runTestPlan reports an observer attach failure after cleanup of owned resources", async (t) => {
  const { tempDir, planPath } = await makeFixtureDir(t, "observer");
  const counts = { serverStopped: 0, browserClosed: 0, contextClosed: 0, pageClosed: 0 };
  const executedSteps: string[] = [];
  const observerError = Object.assign(new Error("synthetic bridge refused"), { code: "ERR_SYNTHETIC_BRIDGE" });

  const outcome = await runTestPlan({
    planPath,
    mode: "mock",
    outDir: path.join(tempDir, "run"),
    _deps: fakeStartupDeps(counts, { observer: observerError }, executedSteps),
  });

  assert.equal(outcome.report.status, "failed");
  assert.equal(outcome.report.error?.code, "ERR_RUN_STARTUP_FAILED");
  assert.match(outcome.report.error?.message ?? "", /observer/);
  assert.match(outcome.report.error?.message ?? "", /ERR_SYNTHETIC_BRIDGE/);
  assertAllStepsSkipped(outcome.report, "ERR_STEP_SKIPPED");
  assert.deepEqual(executedSteps, []);
  assert.deepEqual(counts, { serverStopped: 1, browserClosed: 1, contextClosed: 1, pageClosed: 1 });
});

test("runTestPlan keeps an abort during startup as 'aborted' with every step skipped", async (t) => {
  const { tempDir, planPath } = await makeFixtureDir(t, "abort");
  const counts = { serverStopped: 0, browserClosed: 0, contextClosed: 0, pageClosed: 0 };
  const executedSteps: string[] = [];
  const controller = new AbortController();
  const deps = fakeStartupDeps(counts, {}, executedSteps);

  const outcome = await runTestPlan({
    planPath,
    mode: "mock",
    outDir: path.join(tempDir, "run"),
    signal: controller.signal,
    _deps: {
      ...deps,
      launchBrowser: () => {
        controller.abort();
        return Promise.reject(Object.assign(new Error("launch aborted"), { name: "AbortError" }));
      },
    },
  });

  assert.equal(outcome.report.status, "aborted");
  assert.equal(outcome.report.error?.code, "ERR_RUN_ABORTED");
  assertAllStepsSkipped(outcome.report, "ERR_RUN_ABORTED");
  assert.deepEqual(executedSteps, []);
  assert.equal(counts.serverStopped, 1);
});

test("runAllTestPlans writes a failed aggregate report when shared browser launch fails", async (t) => {
  const { tempDir, plansDir } = await makeFixtureDir(t, "all");
  const counts = { serverStopped: 0, browserClosed: 0, contextClosed: 0, pageClosed: 0 };
  const executedSteps: string[] = [];
  const outDir = path.join(tempDir, "all");

  const outcome = await runAllTestPlans({
    plansDir,
    mode: "mock",
    outDir,
    _deps: fakeStartupDeps(counts, { browser: new Error("synthetic chromium missing") }, executedSteps),
  });

  assert.equal(outcome.report.status, "failed");
  assert.equal(outcome.report.error?.code, "ERR_RUN_STARTUP_FAILED");
  assert.match(outcome.report.error?.message ?? "", /browser/);
  assert.match(outcome.report.error?.message ?? "", /synthetic chromium missing/);
  assert.deepEqual(executedSteps, []);
  assert.equal(counts.serverStopped, 1, "Shared server started before the browser failure must be stopped");

  assert.deepEqual(
    outcome.report.plans.map((entry) => [entry.id, entry.status]),
    [
      ["synthetic-a", "failed"],
      ["synthetic-b", "failed"],
    ]
  );
  assert.equal(outcome.results.length, 2);
  for (const result of outcome.results) {
    assert.equal(result.report.status, "failed");
    assert.equal(result.report.error?.code, "ERR_RUN_STARTUP_FAILED");
    assertAllStepsSkipped(result.report, "ERR_STEP_SKIPPED");
    assert.ok(result.reportPath);
    assert.ok(result.reportPath.startsWith(path.join(outDir, result.report.plan.id)));
    const planDisk = JSON.parse(await readFile(result.reportPath, "utf8")) as PlanReport;
    assert.deepEqual(planDisk.summary, result.report.summary);
  }
  for (const entry of outcome.report.plans) {
    assert.deepEqual(entry.summary, { total: 3, passed: 0, failed: 0, skipped: 3, planned: 0 });
  }

  assert.equal(outcome.reportPath, path.join(outDir, "report.json"));
  const aggregateDisk = JSON.parse(await readFile(outcome.reportPath, "utf8")) as { status: string; plans: unknown[] };
  assert.equal(aggregateDisk.status, "failed");
  assert.equal(aggregateDisk.plans.length, 2);
});

const CLI_CHILD_TIMEOUT_MS = 60_000;

/**
 * Binds a loopback listener that keeps the port reserved for the whole test and
 * destroys connections by default, or keeps them open without sending headers
 * to exercise the reachability probe deadline and caller cancellation.
 */
async function listenLoopbackProbe(t: test.TestContext, stall = false) {
  let onConnection = () => {};
  const connected = new Promise<void>((resolve) => {
    onConnection = resolve;
  });
  const sockets = new Set<Socket>();
  let connections = 0;
  const server = createServer((socket) => {
    connections += 1;
    onConnection();
    sockets.add(socket);
    socket.on("error", () => {});
    socket.on("close", () => sockets.delete(socket));
    if (!stall) socket.destroy();
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      server.off("error", reject);
      resolve();
    });
  });
  t.after(async () => {
    for (const socket of sockets) socket.destroy();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });
  const address = server.address();
  assert.ok(address && typeof address === "object");
  return { port: address.port, connectionCount: () => connections, connected };
}

/** Runs the runner CLI with a bounded lifetime; a timed-out or failed child is killed in test cleanup. */
async function runRunnerCli(t: test.TestContext, args: string[]) {
  const child = spawn(process.execPath, [RUNNER_SCRIPT, ...args], {
    cwd: REPO_ROOT,
    stdio: ["ignore", "pipe", "pipe"],
  });
  t.after(() => {
    if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
  });
  let stdout = "";
  let stderr = "";
  child.stdout.on("data", (chunk: Buffer) => (stdout += chunk.toString("utf8")));
  child.stderr.on("data", (chunk: Buffer) => (stderr += chunk.toString("utf8")));
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const exitCode = await new Promise<number | null>((resolve, reject) => {
      child.once("error", reject);
      child.once("close", (code) => resolve(code));
      timer = setTimeout(() => {
        child.kill("SIGKILL");
        reject(new Error(`run-test-plan CLI did not exit within ${CLI_CHILD_TIMEOUT_MS}ms; stderr: ${stderr}`));
      }, CLI_CHILD_TIMEOUT_MS);
    });
    return { exitCode, stdout, stderr };
  } finally {
    clearTimeout(timer);
  }
}

test("run-test-plan CLI exits nonzero with a skipped-step report when the desktop server is unreachable", async (t) => {
  const { tempDir, planPath } = await makeFixtureDir(t, "cli");
  const listener = await listenLoopbackProbe(t);
  const outDir = path.join(tempDir, "cli");

  const { exitCode, stdout, stderr } = await runRunnerCli(t, [
    "--plan",
    planPath,
    "--real",
    "--allow-network",
    "--desktop-url",
    `http://127.0.0.1:${listener.port}`,
    "--out",
    outDir,
  ]);

  assert.equal(exitCode, 1, `stderr: ${stderr}`);
  assert.ok(listener.connectionCount() >= 1, "Runner must probe the test-owned loopback listener");
  const report = JSON.parse(stdout) as PlanReport;
  assert.equal(report.status, "failed");
  assert.equal(report.error?.code, "ERR_RUN_STARTUP_FAILED");
  assert.match(report.error?.message ?? "", /Could not reach real desktop server/);
  assertAllStepsSkipped(report, "ERR_STEP_SKIPPED");
  const diskReport = JSON.parse(await readFile(path.join(outDir, "report.json"), "utf8")) as PlanReport;
  assert.equal(diskReport.status, "failed");
});

test(
  "existing-server probe deadline reports startup failure when a listener never sends headers",
  { timeout: 15_000 },
  async (t) => {
    const { tempDir, planPath } = await makeFixtureDir(t, "stalled-probe");
    const listener = await listenLoopbackProbe(t, true);
    const url = `http://127.0.0.1:${listener.port}`;
    const controller = new AbortController();
    // The watchdog bounds an old-code replay; it must not be the runner's deadline.
    const watchdog = setTimeout(() => controller.abort(), 5_000);
    t.after(() => {
      clearTimeout(watchdog);
      controller.abort();
    });
    let browserLaunches = 0;
    const { report, reportPath } = await runTestPlan({
      planPath,
      mode: "real",
      allowNetwork: true,
      url,
      outDir: path.join(tempDir, "run"),
      signal: controller.signal,
      _deps: {
        startServer: () =>
          startRealServer({
            url,
            workspaceDir: tempDir,
            signal: controller.signal,
            _deps: { startupTimeoutMs: 1_000 },
          }),
        launchBrowser: () => {
          browserLaunches++;
          throw new Error("must not launch browser");
        },
      },
    });
    assert.ok(listener.connectionCount() >= 1);
    assert.equal(report.status, "failed");
    assert.equal(report.error?.code, "ERR_RUN_STARTUP_FAILED");
    assert.match(report.error?.message ?? "", /Could not reach real desktop server.*within 1000ms/);
    assertAllStepsSkipped(report, "ERR_STEP_SKIPPED");
    assert.equal(browserLaunches, 0);
    assert.ok(reportPath);
    const disk = JSON.parse(await readFile(reportPath, "utf8")) as PlanReport;
    assert.deepEqual(disk.error, report.error);
  }
);

test("existing-server probe combines the startup deadline with caller cancellation", { timeout: 10_000 }, async (t) => {
  const { tempDir } = await makeFixtureDir(t, "cancelled-probe");
  const listener = await listenLoopbackProbe(t, true);
  const controller = new AbortController();
  t.after(() => controller.abort());
  const result = assert.rejects(
    startRealServer({
      url: `http://127.0.0.1:${listener.port}`,
      workspaceDir: tempDir,
      signal: controller.signal,
      _deps: { startupTimeoutMs: 5_000 },
    }),
    (error: unknown) => error instanceof Error && error.name === "AbortError"
  );
  await Promise.race([
    listener.connected,
    result.then(() => {
      throw new Error("Startup settled before the probe connected");
    }),
  ]);
  controller.abort();
  await result;
});
