#!/usr/bin/env node
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { chromium } from "playwright";
import { preparePreviewBundle } from "../tests/preview-bundle.mjs";
import { stopChildProcess } from "../tests/vite-cache.mjs";
import { attachMockDesktopBridge, attachRealApiObserver, executeBrowserStep } from "./test-plan-mock.mjs";
import {
  assertNetworkPolicy,
  DEFAULT_OUT_ROOT,
  listShippedPlanPaths,
  loadPlanFile,
  NEXT_ROOT,
  parseOverrideKey,
  PlanValidationError,
  REPORT_SCHEMA_VERSION,
  REPO_ROOT,
  resolveOutputDir,
  resolvePlanInputs,
  SHIPPED_PLANS_DIR,
} from "./test-plan-schema.mjs";

const USAGE = `Usage: node scripts/run-test-plan.mjs (--plan <path> | --all) [options]

Options:
  --plan <path>                  Path to a declarative Next UI scenario plan JSON file
  --all                          Run all shipped scenario plans under gui/next/test-plans/
  --dry-run                      Validate without browser/jobs; writes validation reports only with explicit --out
  --mock                         Drive Playwright against the local offline mock preview (default)
  --real                         Drive Playwright against a real wgsextractd + CLI desktop server
  --allow-network                Explicitly opt in to plans/steps that declare requiresNetwork: true
  --out <dir>                    Output directory under out/ for report.json and per-step logs (default: out/next-test-plans/)
  --override <[plan-id:]k=v>     Override a declared plan input globally or scoped to one plan (repeatable)
  --desktop-url <loopback-url>   Existing loopback wgsextractd desktop server URL for --real mode
  --url <loopback-url>           Alias for --desktop-url
  --chromium <path>              Optional Chromium executable path
  -h, --help                     Show this help message
`;

const UNSUPPORTED_REAL_SERVER_JSON_MESSAGE =
  "--real --server-json is not supported because the dev preview proxy omits /api/next/* routes, " +
  "operation schemas, estimates, and job submissions. Connect to an authorized running desktop server " +
  "(wgsextractd) with --real --desktop-url <loopback-url> --allow-network. " +
  "Configure network consent through desktop Settings first; --allow-network does not replace desktop consent.";

function createAbortError(message = "Test plan run aborted") {
  const error = new Error(message);
  error.name = "AbortError";
  error.code = "ERR_RUN_ABORTED";
  return error;
}

function isAbortError(error, signal) {
  if (signal?.aborted) return true;
  if (!error || typeof error !== "object") return false;
  if ("code" in error && (error.code === "ERR_RUN_ABORTED" || error.code === "ABORT_ERR")) return true;
  if ("name" in error && error.name === "AbortError") return true;
  return false;
}

function isUnsafeOutDirError(error) {
  return (
    error instanceof PlanValidationError && (error.code === "ERR_UNSAFE_OUT_DIR" || error.code === "ERR_PATH_TRAVERSAL")
  );
}

/** Confines a directory path under REPO_ROOT/out right before creating it. */
async function ensureConfinedDir(dirPath, { cwd = process.cwd() } = {}) {
  const confined = resolveOutputDir(dirPath, { cwd });
  await mkdir(confined, { recursive: true });
  return resolveOutputDir(confined, { cwd });
}

/** Confines a file path and its parent directory under REPO_ROOT/out right before writing. */
async function writeConfinedFile(filePath, content, { cwd = process.cwd() } = {}) {
  const confinedFile = resolveOutputDir(filePath, { cwd });
  const confinedParent = resolveOutputDir(path.dirname(confinedFile), { cwd });
  await mkdir(confinedParent, { recursive: true });
  const finalPath = resolveOutputDir(confinedFile, { cwd });
  await writeFile(finalPath, content, "utf8");
  return finalPath;
}

function assertRealServerOptions({ mode, url, serverJson }) {
  if ((url || serverJson) && mode !== "real") {
    throw new PlanValidationError("--desktop-url, --url, and --server-json require --real mode", {
      code: "ERR_INVALID_ARGS",
    });
  }
  if (serverJson) {
    throw new PlanValidationError(UNSUPPORTED_REAL_SERVER_JSON_MESSAGE, {
      code: "ERR_UNSUPPORTED_REAL_SERVER_JSON",
    });
  }
}

const liveChildren = new Set();

function killLiveChildrenOnExit() {
  for (const child of liveChildren) {
    try {
      stopChildProcess(child, "SIGKILL");
    } catch {
      // Child already exited or invalid PID during shutdown.
    }
  }
  liveChildren.clear();
}

process.prependListener("exit", killLiveChildrenOnExit);

function parseOverridePairs(rawList = []) {
  const overrides = {};
  for (const entry of rawList) {
    if (typeof entry !== "string") {
      throw new PlanValidationError("Override entry must be a string", { code: "ERR_INVALID_OVERRIDE" });
    }
    const separator = entry.indexOf("=");
    if (separator <= 0) {
      throw new PlanValidationError(`Invalid --override "${entry}"; expected [plan-id:]key=value`, {
        code: "ERR_INVALID_OVERRIDE",
      });
    }
    const rawKey = entry.slice(0, separator).trim();
    const parsed = parseOverrideKey(rawKey);
    const normalizedKey = parsed.planId ? `${parsed.planId}:${parsed.key}` : parsed.key;
    const value = entry.slice(separator + 1);
    overrides[normalizedKey] = value;
  }
  return overrides;
}

/** Parses CLI arguments into validated runner options. */
export function parseRunnerArgs(argv = process.argv.slice(2)) {
  const { values } = parseArgs({
    args: argv,
    strict: true,
    options: {
      plan: { type: "string" },
      all: { type: "boolean", default: false },
      "dry-run": { type: "boolean", default: false },
      mock: { type: "boolean", default: false },
      real: { type: "boolean", default: false },
      "allow-network": { type: "boolean", default: false },
      out: { type: "string" },
      override: { type: "string", multiple: true },
      url: { type: "string" },
      "desktop-url": { type: "string" },
      "server-json": { type: "string" },
      chromium: { type: "string" },
      help: { type: "boolean", short: "h", default: false },
    },
  });

  if (values.help) return { help: true };
  if (values.mock && values.real) {
    throw new PlanValidationError("Cannot combine --mock and --real", { code: "ERR_INVALID_ARGS" });
  }
  if (values.plan && values.all) {
    throw new PlanValidationError("Specify either --plan <path> or --all, not both", { code: "ERR_INVALID_ARGS" });
  }
  if (!values.plan && !values.all) {
    throw new PlanValidationError("Missing required target: pass --plan <path> or --all", {
      code: "ERR_INVALID_ARGS",
    });
  }
  if (values.url && values["desktop-url"]) {
    throw new PlanValidationError("Specify either --desktop-url or --url, not both", { code: "ERR_INVALID_ARGS" });
  }
  const mode = values.real ? "real" : "mock";
  const url = values["desktop-url"] ?? values.url ?? null;
  const serverJson = values["server-json"] ?? null;
  assertRealServerOptions({ mode, url, serverJson });
  return {
    help: false,
    plan: values.plan ?? null,
    all: values.all,
    dryRun: values["dry-run"],
    mode,
    allowNetwork: values["allow-network"],
    out: values.out ?? null,
    overrides: parseOverridePairs(values.override ?? []),
    url,
    serverJson: null,
    chromium: values.chromium ?? null,
  };
}

function assertLoopbackUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new PlanValidationError(`Invalid --url: ${String(rawUrl)}`, { code: "ERR_INVALID_URL" });
  }
  const host = parsed.hostname.toLowerCase();
  if (parsed.protocol !== "http:" || !["127.0.0.1", "localhost", "[::1]", "::1"].includes(host)) {
    throw new PlanValidationError(`--url must target a local loopback HTTP server (got ${rawUrl})`, {
      code: "ERR_INVALID_URL",
    });
  }
  return parsed.origin;
}

export async function terminateChildGracefully(child, { stopChild = stopChildProcess, killTimeoutMs = 3_000 } = {}) {
  if (!child || child.exitCode !== null || child.signalCode !== null) {
    liveChildren.delete(child);
    return;
  }
  let resolveExit;
  let exited = false;
  const onExit = () => {
    exited = true;
    resolveExit?.();
  };
  const exitPromise = new Promise((resolve) => {
    resolveExit = resolve;
  });
  child.once("exit", onExit);
  let killTimer;
  try {
    try {
      stopChild(child, "SIGTERM");
    } catch {
      return;
    }
    if (exited || child.exitCode !== null || child.signalCode !== null) {
      return;
    }
    await Promise.race([
      exitPromise,
      new Promise((resolve) => {
        killTimer = setTimeout(() => {
          if (!exited && child.exitCode === null && child.signalCode === null) {
            try {
              stopChild(child, "SIGKILL");
            } catch {
              // Already exited.
            }
          }
          resolve();
        }, killTimeoutMs);
        killTimer.unref?.();
      }),
    ]);
  } finally {
    clearTimeout(killTimer);
    child.off("exit", onExit);
    liveChildren.delete(child);
  }
}

/**
 * Guards a spawned child's startup/readiness wait with error, exit, timeout,
 * and AbortSignal handlers, always terminating the child via `stopChildProcess`
 * on any startup failure before rethrowing.
 */
export async function waitForChildStartup(
  child,
  {
    waitForReady,
    signal,
    timeoutMs = 20_000,
    label = "child process",
    stopChild = stopChildProcess,
    killTimeoutMs = 3_000,
  }
) {
  liveChildren.add(child);
  let logs = "";
  const appendLogs = (chunk) => {
    logs += String(chunk);
  };
  child.stdout?.on("data", appendLogs);
  child.stderr?.on("data", appendLogs);

  let termination;
  const terminate = () => (termination ??= terminateChildGracefully(child, { stopChild, killTimeoutMs }));
  const onAbort = () => {
    void terminate();
  };
  signal?.addEventListener("abort", onAbort, { once: true });

  try {
    if (signal?.aborted) {
      throw createAbortError(`Aborted while starting ${label}`);
    }
    const value = await new Promise((resolve, reject) => {
      let settled = false;
      let timer;
      let teardownReady = null;
      const cleanup = () => {
        clearTimeout(timer);
        if (typeof teardownReady === "function") {
          teardownReady();
          teardownReady = null;
        }
        child.off("exit", onExit);
        child.off("error", onError);
        signal?.removeEventListener("abort", onAbortReject);
      };
      const finishResolve = (readyValue) => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve(readyValue);
      };
      const finishReject = (error) => {
        if (settled) return;
        settled = true;
        cleanup();
        reject(error);
      };
      const onExit = (code, exitSignal) => {
        finishReject(new Error(`${label} exited before readiness (code=${code}, signal=${exitSignal}):\n${logs}`));
      };
      const onError = (error) => {
        finishReject(error instanceof Error ? error : new Error(String(error)));
      };
      const onAbortReject = () => {
        finishReject(createAbortError(`Aborted while waiting for ${label}`));
      };

      child.once("exit", onExit);
      child.once("error", onError);
      signal?.addEventListener("abort", onAbortReject, { once: true });
      timer = setTimeout(() => {
        finishReject(new Error(`Timed out starting ${label}:\n${logs}`));
      }, timeoutMs);
      timer.unref?.();

      teardownReady = waitForReady({
        resolve: finishResolve,
        reject: finishReject,
        getLogs: () => logs,
      });
    });

    return {
      value,
      async stop() {
        signal?.removeEventListener("abort", onAbort);
        child.stdout?.off("data", appendLogs);
        child.stderr?.off("data", appendLogs);
        await terminate();
      },
    };
  } catch (error) {
    signal?.removeEventListener("abort", onAbort);
    child.stdout?.off("data", appendLogs);
    child.stderr?.off("data", appendLogs);
    await terminate();
    throw error;
  }
}

async function startMockPreviewServer(signal) {
  if (signal?.aborted) throw createAbortError();
  const bundleDir = await preparePreviewBundle(NEXT_ROOT, signal);
  const child = spawn(
    process.execPath,
    [
      "scripts/dev.mjs",
      "--bundle-dir",
      bundleDir,
      "--mock-speed",
      "60",
      "--mock-guided",
      "--mock-tool-jobs",
      "--port",
      "0",
    ],
    {
      cwd: NEXT_ROOT,
      env: { ...process.env, WGSE_DEV_BUILD: "0" },
      detached: process.platform !== "win32",
      stdio: ["ignore", "pipe", "pipe", "ipc"],
    }
  );
  const started = await waitForChildStartup(child, {
    label: "mock preview bridge",
    signal,
    timeoutMs: 20_000,
    waitForReady: ({ resolve }) => {
      const onMessage = (msg) => {
        if (msg && typeof msg === "object" && msg.type === "ready" && Number.isInteger(msg.port) && msg.port > 0) {
          resolve(msg.port);
        }
      };
      child.on("message", onMessage);
      return () => {
        child.off("message", onMessage);
      };
    },
  });
  return {
    url: `http://127.0.0.1:${started.value}`,
    stop: started.stop,
  };
}

export async function startRealServer({ url, serverJson, workspaceDir, signal, _deps = {} }) {
  assertRealServerOptions({ mode: "real", url, serverJson });
  if (signal?.aborted) throw createAbortError();

  const fetchImpl = _deps.fetchImpl ?? fetch;
  const startupTimeoutMs = _deps.startupTimeoutMs ?? 30_000;
  if (url) {
    const origin = assertLoopbackUrl(url);
    const probeSignal = globalThis.AbortSignal.any([
      globalThis.AbortSignal.timeout(startupTimeoutMs),
      ...(signal ? [signal] : []),
    ]);
    const probe = await fetchImpl(`${origin}/next/`, { redirect: "manual", signal: probeSignal }).catch(() => null);
    await probe?.body?.cancel();
    if (!probe?.ok) {
      if (signal?.aborted) throw createAbortError();
      const deadline = probeSignal.aborted ? ` within ${startupTimeoutMs}ms` : "";
      throw new Error(`Could not reach real desktop server at ${origin}${deadline}`);
    }
    return { url: origin, async stop() {} };
  }

  // Self-spawn isolated wgsextractd desktop server in its own process group.
  const spawnImpl = _deps.spawnImpl ?? spawn;
  const stopChild = _deps.stopChild ?? stopChildProcess;
  const killTimeoutMs = _deps.killTimeoutMs ?? 3_000;

  let daemonBin = _deps.daemonBin ?? null;
  let daemonArgs = _deps.daemonArgs ?? null;
  if (!daemonBin || !daemonArgs) {
    const { defaultDesktopAssetArgs, ensureWgsextractd, guiRoot } =
      await import("../../app/scripts/wgsextractd-bin.mjs");
    const { appSupportDirectoryFor, configureOfflineVerification } =
      await import("../../app/scripts/offline-verification-settings.mjs");
    daemonBin = daemonBin ?? ensureWgsextractd();
    const confinedWorkspace = resolveOutputDir(workspaceDir);
    const homeDir = resolveOutputDir(path.join(confinedWorkspace, "home"));
    const expectedAppSupport = resolveOutputDir(appSupportDirectoryFor(homeDir, "verification"));
    resolveOutputDir(path.join(expectedAppSupport, "settings.json"));
    const realWorkspaceDir = resolveOutputDir(path.join(confinedWorkspace, "workspace"));
    await ensureConfinedDir(confinedWorkspace);
    const { appSupportDir, settingsFile } = await configureOfflineVerification(confinedWorkspace);
    daemonArgs = [
      "--host",
      "127.0.0.1",
      "--port",
      "0",
      "--bundle",
      path.join(guiRoot, "examples", "WGSExtract"),
      "--workspace-dir",
      realWorkspaceDir,
      "--app-support-dir",
      appSupportDir,
      "--app-settings-file",
      settingsFile,
      "--native-jobs",
      "--native-library",
      "--viewer-files",
      ...defaultDesktopAssetArgs(),
    ];
  }

  const child = spawnImpl(daemonBin, daemonArgs, {
    cwd: REPO_ROOT,
    detached: process.platform !== "win32",
    stdio: ["ignore", "pipe", "pipe"],
  });

  const started = await waitForChildStartup(child, {
    label: "wgsextractd",
    signal,
    timeoutMs: startupTimeoutMs,
    stopChild,
    killTimeoutMs,
    waitForReady: ({ resolve, getLogs }) => {
      const onData = () => {
        const match = /http:\/\/127\.0\.0\.1:\d+/.exec(getLogs());
        if (match) resolve(match[0]);
      };
      child.stdout?.on("data", onData);
      child.stderr?.on("data", onData);
      return () => {
        child.stdout?.off("data", onData);
        child.stderr?.off("data", onData);
      };
    },
  });

  return {
    url: started.value,
    stop: started.stop,
  };
}

function resolveChromiumPath(overridePath) {
  if (overridePath) return overridePath;
  const systemChromium = "/usr/bin/chromium";
  if (!existsSync(chromium.executablePath()) && existsSync(systemChromium)) {
    return systemChromium;
  }
  return undefined;
}

function createNetworkSummary(plan, { mode, allowNetwork, externalRequestsBlocked = 0 }) {
  const effective = mode === "real" && allowNetwork ? "online" : !plan.requiresNetwork ? "offline" : "mock-simulated";
  return {
    required: plan.requiresNetwork,
    allowed: allowNetwork,
    effective,
    networkSteps: [...plan.networkSteps],
    consentSteps: plan.consentSteps.map((item) => ({ ...item })),
    externalRequestsBlocked,
  };
}

function assertRealExecutionPolicy({ mode, dryRun, allowNetwork }) {
  // Browser request interception cannot constrain network requests made by the daemon.
  if (mode === "real" && !dryRun && !allowNetwork) {
    throw new PlanValidationError(
      "Offline real execution is unsupported: the runner cannot enforce daemon network isolation. Use --mock, or explicitly authorize network with --allow-network.",
      { code: "ERR_REAL_OFFLINE_UNSUPPORTED" }
    );
  }
}

function assertRealNetworkSetup({ mode, dryRun, url, sharedServer }) {
  if (mode === "real" && !dryRun && !url && !sharedServer) {
    throw new PlanValidationError(
      "Self-spawned real network scenarios are unsupported: isolated startup defers desktop network consent. Use --desktop-url with a server authorized through desktop Settings and --allow-network.",
      { code: "ERR_REAL_NETWORK_SETUP_UNSUPPORTED" }
    );
  }
}

function serializeError(error) {
  if (!error) return null;
  return {
    name: error instanceof Error ? error.name : "Error",
    code: error && typeof error === "object" && "code" in error ? String(error.code) : "ERR_STEP_FAILED",
    message: error instanceof Error ? error.message : String(error),
  };
}

const STARTUP_PHASE_LABELS = {
  "start-server": "Could not start the test server",
  "launch-browser": "Could not launch the browser",
  "open-page": "Could not open a browser page",
  "attach-observer": "Could not attach the test observer",
};

/** Serializes a failure from server, browser, page, or observer setup before any step ran. */
function serializeStartupError(error, phase) {
  const causeCode = error && typeof error === "object" && "code" in error ? String(error.code) : null;
  const causeMessage = error instanceof Error ? error.message : String(error);
  return {
    name: "PlanStartupError",
    code: "ERR_RUN_STARTUP_FAILED",
    message: `${STARTUP_PHASE_LABELS[phase]}: ${causeCode ? `[${causeCode}] ` : ""}${causeMessage}`,
  };
}

/** Records a step that never started because the run aborted or failed first. */
function createUnrunStepResult(step, { aborted, runError }) {
  return {
    id: step.id,
    title: step.title,
    kind: step.kind,
    route: step.route,
    op: step.op,
    dependsOn: step.dependsOn,
    requiresNetwork: step.requiresNetwork,
    consent: step.consent,
    status: "skipped",
    durationMs: 0,
    logFile: null,
    observedOps: [],
    error: aborted
      ? { name: "AbortError", code: "ERR_RUN_ABORTED", message: "Run aborted" }
      : {
          name: "StepSkipped",
          code: "ERR_STEP_SKIPPED",
          message: `Skipped because the run failed before this step: ${runError?.message ?? "unknown error"}`,
        },
  };
}

function buildPlanReport({
  plan,
  resolvedPlanPath,
  mode,
  allowNetwork,
  externalRequestsBlocked,
  status,
  startedAt,
  startedMs,
  outDir,
  totalSteps,
  stepResults,
  resolvedInputs,
  error,
}) {
  return {
    schemaVersion: REPORT_SCHEMA_VERSION,
    runner: "wgsextract-next-test-plan",
    mode,
    dryRun: false,
    network: createNetworkSummary(plan, { mode, allowNetwork, externalRequestsBlocked }),
    plan: {
      id: plan.id,
      title: plan.title,
      path: path.relative(REPO_ROOT, resolvedPlanPath) || resolvedPlanPath,
      schemaVersion: plan.schemaVersion,
    },
    status,
    startedAt,
    finishedAt: new Date().toISOString(),
    durationMs: Date.now() - startedMs,
    outDir,
    summary: {
      total: totalSteps,
      passed: stepResults.filter((item) => item.status === "passed").length,
      failed: stepResults.filter((item) => item.status === "failed").length,
      skipped: stepResults.filter((item) => item.status === "skipped").length,
      planned: 0,
    },
    resolvedInputs,
    steps: stepResults,
    error,
  };
}

/**
 * Executes (or dry-runs) a single declarative Next UI E2E scenario plan.
 * Returns `{ report, reportPath }` without mutating disk when `dryRun: true` and `outDir` is null.
 */
export async function runTestPlan({
  planPath,
  mode = "mock",
  dryRun = false,
  allowNetwork = false,
  outDir = null,
  overrides = {},
  url = null,
  serverJson = null,
  chromiumPath = null,
  allowedRoot,
  cwd = process.cwd(),
  signal,
  sharedServer = null,
  sharedBrowser = null,
  knownPlanIds,
  _deps = {},
}) {
  const startedAt = new Date().toISOString();
  const startedMs = Date.now();
  assertRealServerOptions({ mode, url, serverJson });
  const { plan, planPath: resolvedPlanPath } = loadPlanFile(planPath, { cwd, allowedRoot });

  // Always enforce offline-by-default before any launch or mutation.
  assertNetworkPolicy(plan, { allowNetwork });

  const resolvedOut = outDir
    ? resolveOutputDir(outDir, { cwd })
    : dryRun
      ? null
      : resolveOutputDir(path.join(DEFAULT_OUT_ROOT, plan.id), { cwd });
  const workspace = resolvedOut ? resolveOutputDir(path.join(resolvedOut, "workspace"), { cwd }) : "/workspace";
  const resolvedInputs = resolvePlanInputs(plan, overrides, {
    workspace,
    outDir: resolvedOut ?? "/workspace/out",
    mode,
    knownPlanIds,
  });

  assertRealExecutionPolicy({ mode, dryRun, allowNetwork });
  assertRealNetworkSetup({ mode, dryRun, url, sharedServer });

  const stepById = new Map(plan.steps.map((step) => [step.id, step]));
  const orderedSteps = plan.executionOrder.map((id) => stepById.get(id));

  if (dryRun) {
    const finishedAt = new Date().toISOString();
    const wasAborted = Boolean(signal?.aborted);
    const report = {
      schemaVersion: REPORT_SCHEMA_VERSION,
      runner: "wgsextract-next-test-plan",
      mode,
      dryRun: true,
      network: createNetworkSummary(plan, { mode, allowNetwork, externalRequestsBlocked: 0 }),
      plan: {
        id: plan.id,
        title: plan.title,
        path: path.relative(REPO_ROOT, resolvedPlanPath) || resolvedPlanPath,
        schemaVersion: plan.schemaVersion,
      },
      status: wasAborted ? "aborted" : "passed",
      startedAt,
      finishedAt,
      durationMs: Date.now() - startedMs,
      outDir: resolvedOut,
      summary: {
        total: orderedSteps.length,
        passed: 0,
        failed: 0,
        skipped: wasAborted ? orderedSteps.length : 0,
        planned: wasAborted ? 0 : orderedSteps.length,
      },
      resolvedInputs,
      steps: orderedSteps.map((step) => ({
        id: step.id,
        title: step.title,
        kind: step.kind,
        route: step.route,
        op: step.op,
        dependsOn: step.dependsOn,
        requiresNetwork: step.requiresNetwork,
        consent: step.consent,
        status: wasAborted ? "skipped" : "planned",
        durationMs: 0,
        logFile: null,
        observedOps: [],
        error: wasAborted ? { name: "AbortError", code: "ERR_RUN_ABORTED", message: "Run aborted" } : null,
      })),
      error: wasAborted ? { name: "AbortError", code: "ERR_RUN_ABORTED", message: "Test plan run aborted" } : null,
    };
    let reportPath = null;
    if (resolvedOut) {
      const confinedReportPath = resolveOutputDir(path.join(resolvedOut, "report.json"), { cwd });
      await ensureConfinedDir(resolvedOut, { cwd });
      reportPath = await writeConfinedFile(confinedReportPath, `${JSON.stringify(report, null, 2)}\n`, { cwd });
    }
    return { report, reportPath };
  }

  const stepsDir = resolveOutputDir(path.join(resolvedOut, "steps"), { cwd });
  resolveOutputDir(path.join(resolvedOut, "report.json"), { cwd });
  for (let index = 0; index < orderedSteps.length; index++) {
    const prefix = String(index + 1).padStart(2, "0");
    resolveOutputDir(path.join(stepsDir, `${prefix}-${orderedSteps[index].id}.log`), { cwd });
  }
  await ensureConfinedDir(stepsDir, { cwd });

  const ownedServer = !sharedServer;
  const ownedBrowser = !sharedBrowser;
  let server = sharedServer;
  let browser = sharedBrowser;
  let context = null;
  let page = null;
  let observer = null;
  const stepResults = [];
  let fatalError = null;
  let failedStepId = null;
  let startupPhase = null;
  let aborted = Boolean(signal?.aborted);

  const onRunAbort = () => {
    aborted = true;
    void page?.close().catch(() => undefined);
  };
  signal?.addEventListener("abort", onRunAbort, { once: true });

  const startServerImpl =
    _deps.startServer ??
    (() =>
      mode === "mock"
        ? startMockPreviewServer(signal)
        : startRealServer({ url, serverJson, workspaceDir: resolvedOut, signal }));
  const launchBrowserImpl =
    _deps.launchBrowser ?? (() => chromium.launch({ executablePath: resolveChromiumPath(chromiumPath) }));
  const attachObserverImpl =
    _deps.attachObserver ??
    ((activePage, { baseUrl, log }) =>
      mode === "mock"
        ? attachMockDesktopBridge(activePage, { baseUrl, allowNetwork, workspace, log })
        : attachRealApiObserver(activePage, { baseUrl }));
  const executeStepImpl = _deps.executeStep ?? executeBrowserStep;

  try {
    if (!aborted) {
      if (!server) {
        startupPhase = "start-server";
        server = await startServerImpl({ mode, url, workspaceDir: resolvedOut, signal });
      }
      if (signal?.aborted) {
        aborted = true;
      }
    }
    if (!aborted) {
      if (!browser) {
        startupPhase = "launch-browser";
        browser = await launchBrowserImpl({ chromiumPath, signal });
      }
      if (signal?.aborted) {
        aborted = true;
      }
    }
    if (!aborted) {
      startupPhase = "open-page";
      context = await browser.newContext({ viewport: { width: 1280, height: 900 }, locale: "en-US" });
      page = await context.newPage();

      const sharedLogs = [];
      const appendSharedLog = (line) => sharedLogs.push(`[${new Date().toISOString()}] ${line}`);

      startupPhase = "attach-observer";
      observer = await attachObserverImpl(page, { baseUrl: server.url, log: appendSharedLog });
    }
    startupPhase = null;

    const completedIds = new Set();
    for (let index = 0; index < orderedSteps.length; index++) {
      const step = orderedSteps[index];
      const prefix = String(index + 1).padStart(2, "0");
      const logRelPath = path.posix.join("steps", `${prefix}-${step.id}.log`);
      const logAbsPath = path.join(resolvedOut, logRelPath);
      const stepLines = [];
      const log = (message) => stepLines.push(`[${new Date().toISOString()}] ${message}`);

      if (aborted || signal?.aborted) {
        aborted = true;
        const reason = "Run aborted";
        log(reason);
        await writeConfinedFile(logAbsPath, `${stepLines.join("\n")}\n`, { cwd });
        stepResults.push({
          id: step.id,
          title: step.title,
          kind: step.kind,
          route: step.route,
          op: step.op,
          dependsOn: step.dependsOn,
          requiresNetwork: step.requiresNetwork,
          consent: step.consent,
          status: "skipped",
          durationMs: 0,
          logFile: logRelPath,
          observedOps: [],
          error: { name: "AbortError", code: "ERR_RUN_ABORTED", message: reason },
        });
        continue;
      }

      const failedDep = step.dependsOn.find((dep) => !completedIds.has(dep));
      if (failedDep) {
        const reason = `Skipped because dependency "${failedDep}" did not pass`;
        log(reason);
        await writeConfinedFile(logAbsPath, `${stepLines.join("\n")}\n`, { cwd });
        stepResults.push({
          id: step.id,
          title: step.title,
          kind: step.kind,
          route: step.route,
          op: step.op,
          dependsOn: step.dependsOn,
          requiresNetwork: step.requiresNetwork,
          consent: step.consent,
          status: "skipped",
          durationMs: 0,
          logFile: logRelPath,
          observedOps: [],
          error: { name: "StepSkipped", code: "ERR_STEP_SKIPPED", message: reason },
        });
        continue;
      }

      const stepStart = Date.now();
      try {
        const observedOps = await executeStepImpl(page, step, {
          baseUrl: server.url,
          observer,
          resolvedInputs,
          workspace,
          outDir: resolvedOut,
          signal,
          log,
        });
        completedIds.add(step.id);
        log(`Step "${step.id}" passed (${Date.now() - stepStart}ms)`);
        await writeConfinedFile(logAbsPath, `${stepLines.join("\n")}\n`, { cwd });
        stepResults.push({
          id: step.id,
          title: step.title,
          kind: step.kind,
          route: step.route,
          op: step.op,
          dependsOn: step.dependsOn,
          requiresNetwork: step.requiresNetwork,
          consent: step.consent,
          status: "passed",
          durationMs: Date.now() - stepStart,
          logFile: logRelPath,
          observedOps,
          error: null,
        });
      } catch (error) {
        if (isUnsafeOutDirError(error)) {
          throw error;
        }
        const stepAborted = aborted || isAbortError(error, signal);
        if (stepAborted) {
          aborted = true;
          log("Run aborted during step execution");
          await writeConfinedFile(logAbsPath, `${stepLines.join("\n")}\n`, { cwd });
          stepResults.push({
            id: step.id,
            title: step.title,
            kind: step.kind,
            route: step.route,
            op: step.op,
            dependsOn: step.dependsOn,
            requiresNetwork: step.requiresNetwork,
            consent: step.consent,
            status: "skipped",
            durationMs: Date.now() - stepStart,
            logFile: logRelPath,
            observedOps: [...(observer?.getObservedOps()?.entries() ?? [])].map(([op, status]) => ({ op, status })),
            error: { name: "AbortError", code: "ERR_RUN_ABORTED", message: "Run aborted" },
          });
        } else {
          failedStepId ??= step.id;
          log(`ERROR: ${error instanceof Error ? (error.stack ?? error.message) : String(error)}`);
          await writeConfinedFile(logAbsPath, `${stepLines.join("\n")}\n`, { cwd });
          stepResults.push({
            id: step.id,
            title: step.title,
            kind: step.kind,
            route: step.route,
            op: step.op,
            dependsOn: step.dependsOn,
            requiresNetwork: step.requiresNetwork,
            consent: step.consent,
            status: "failed",
            durationMs: Date.now() - stepStart,
            logFile: logRelPath,
            observedOps: [...(observer?.getObservedOps()?.entries() ?? [])].map(([op, status]) => ({ op, status })),
            error: serializeError(error),
          });
        }
      }
    }
  } catch (error) {
    if (isUnsafeOutDirError(error)) {
      throw error;
    }
    if (aborted || isAbortError(error, signal)) {
      aborted = true;
    } else {
      fatalError = startupPhase ? serializeStartupError(error, startupPhase) : serializeError(error);
    }
  } finally {
    signal?.removeEventListener("abort", onRunAbort);
    await page?.close().catch(() => undefined);
    await context?.close().catch(() => undefined);
    if (ownedBrowser) await browser?.close().catch(() => undefined);
    if (ownedServer) await server?.stop().catch(() => undefined);
  }

  const wasAborted = aborted || Boolean(signal?.aborted);
  const recordedStepIds = new Set(stepResults.map((item) => item.id));
  for (const step of orderedSteps) {
    if (!recordedStepIds.has(step.id)) {
      stepResults.push(createUnrunStepResult(step, { aborted: wasAborted, runError: fatalError }));
    }
  }
  const failed = stepResults.filter((item) => item.status === "failed").length;
  const status = wasAborted ? "aborted" : fatalError || failed > 0 ? "failed" : "passed";
  const report = buildPlanReport({
    plan,
    resolvedPlanPath,
    mode,
    allowNetwork,
    externalRequestsBlocked: observer?.getExternalRequestsBlocked() ?? 0,
    status,
    startedAt,
    startedMs,
    outDir: resolvedOut,
    totalSteps: orderedSteps.length,
    stepResults,
    resolvedInputs,
    error: wasAborted
      ? { name: "AbortError", code: "ERR_RUN_ABORTED", message: "Test plan run aborted" }
      : (fatalError ??
        (failedStepId
          ? { name: "PlanStepError", code: "ERR_STEP_FAILED", message: `Step "${failedStepId}" failed` }
          : null)),
  });

  const reportPath = await writeConfinedFile(
    path.join(resolvedOut, "report.json"),
    `${JSON.stringify(report, null, 2)}\n`,
    { cwd }
  );
  return { report, reportPath };
}

/** Runs all shipped scenario plans under `gui/next/test-plans/` and writes an aggregate report. */
export async function runAllTestPlans({
  plansDir = SHIPPED_PLANS_DIR,
  mode = "mock",
  dryRun = false,
  allowNetwork = false,
  outDir = null,
  overrides = {},
  url = null,
  serverJson = null,
  chromiumPath = null,
  cwd = process.cwd(),
  signal,
  _deps = {},
}) {
  assertRealServerOptions({ mode, url, serverJson });
  const planPaths = listShippedPlanPaths(plansDir);
  const resolvedOut = outDir
    ? resolveOutputDir(outDir, { cwd })
    : dryRun
      ? null
      : resolveOutputDir(DEFAULT_OUT_ROOT, { cwd });
  const startedAt = new Date().toISOString();
  const startedMs = Date.now();

  if (resolvedOut) {
    resolveOutputDir(path.join(resolvedOut, "report.json"), { cwd });
  }

  // Preload and prevalidate ALL selected plans (network policy + output confinement + overrides)
  // before launching any browser or server.
  const loadedPlans = planPaths.map((planPath) => loadPlanFile(planPath, { cwd }));
  const knownPlanIds = new Set(loadedPlans.map(({ plan }) => plan.id));
  const resolvedInputsByPlanId = new Map();
  for (const { plan } of loadedPlans) {
    assertNetworkPolicy(plan, { allowNetwork });
    const planOut = resolvedOut ? resolveOutputDir(path.join(resolvedOut, plan.id), { cwd }) : null;
    const workspace = planOut ? resolveOutputDir(path.join(planOut, "workspace"), { cwd }) : "/workspace";
    if (planOut) {
      resolveOutputDir(path.join(planOut, "report.json"), { cwd });
      if (!dryRun) {
        const planStepsDir = resolveOutputDir(path.join(planOut, "steps"), { cwd });
        for (let index = 0; index < plan.executionOrder.length; index++) {
          const prefix = String(index + 1).padStart(2, "0");
          resolveOutputDir(path.join(planStepsDir, `${prefix}-${plan.executionOrder[index]}.log`), { cwd });
        }
      }
    }
    resolvedInputsByPlanId.set(
      plan.id,
      resolvePlanInputs(plan, overrides, {
        workspace,
        outDir: planOut ?? "/workspace/out",
        mode,
        knownPlanIds,
      })
    );
  }

  assertRealExecutionPolicy({ mode, dryRun, allowNetwork });
  assertRealNetworkSetup({ mode, dryRun, url });

  let sharedServer = null;
  let sharedBrowser = null;
  let sharedStartupPhase = null;
  let sharedStartupError = null;
  let aborted = Boolean(signal?.aborted);
  const results = [];

  const startSharedServer = _deps.startServer ?? (() => startMockPreviewServer(signal));
  const launchSharedBrowser =
    _deps.launchBrowser ?? (() => chromium.launch({ executablePath: resolveChromiumPath(chromiumPath) }));

  try {
    if (!dryRun && mode === "mock" && !aborted) {
      sharedStartupPhase = "start-server";
      sharedServer = await startSharedServer({ mode, url, signal });
      if (signal?.aborted) {
        aborted = true;
      }
      if (!aborted) {
        sharedStartupPhase = "launch-browser";
        sharedBrowser = await launchSharedBrowser({ chromiumPath, signal });
        if (signal?.aborted) {
          aborted = true;
        }
      }
      sharedStartupPhase = null;
    }

    for (const { plan, planPath } of loadedPlans) {
      if (aborted || signal?.aborted) {
        aborted = true;
        break;
      }
      const planOut = resolvedOut ? resolveOutputDir(path.join(resolvedOut, plan.id), { cwd }) : null;
      const result = await runTestPlan({
        planPath,
        mode,
        dryRun,
        allowNetwork,
        outDir: planOut,
        overrides,
        url,
        serverJson,
        chromiumPath,
        cwd,
        signal,
        sharedServer,
        sharedBrowser,
        knownPlanIds,
        _deps,
      });
      results.push(result);
      if (signal?.aborted || result.report.status === "aborted") {
        aborted = true;
        break;
      }
    }
  } catch (error) {
    if (isUnsafeOutDirError(error)) {
      throw error;
    }
    if (isAbortError(error, signal)) {
      aborted = true;
    } else if (sharedStartupPhase) {
      sharedStartupError = serializeStartupError(error, sharedStartupPhase);
    } else {
      throw error;
    }
  } finally {
    await sharedBrowser?.close().catch(() => undefined);
    await sharedServer?.stop().catch(() => undefined);
  }

  if (sharedStartupError) {
    // Shared setup failed before any plan ran: record each plan as failed with every step skipped.
    for (const { plan, planPath: resolvedPlanPath } of loadedPlans) {
      const planOut = resolveOutputDir(path.join(resolvedOut, plan.id), { cwd });
      const orderedSteps = plan.executionOrder.map((id) => plan.steps.find((step) => step.id === id));
      const report = buildPlanReport({
        plan,
        resolvedPlanPath,
        mode,
        allowNetwork,
        externalRequestsBlocked: 0,
        status: "failed",
        startedAt,
        startedMs,
        outDir: planOut,
        totalSteps: orderedSteps.length,
        stepResults: orderedSteps.map((step) =>
          createUnrunStepResult(step, { aborted: false, runError: sharedStartupError })
        ),
        resolvedInputs: resolvedInputsByPlanId.get(plan.id),
        error: sharedStartupError,
      });
      const reportPath = await writeConfinedFile(
        path.join(planOut, "report.json"),
        `${JSON.stringify(report, null, 2)}\n`,
        { cwd }
      );
      results.push({ report, reportPath });
    }
  }

  const wasAborted = aborted || Boolean(signal?.aborted) || results.some((item) => item.report.status === "aborted");
  const allPassed =
    !wasAborted && results.length === loadedPlans.length && results.every((item) => item.report.status === "passed");
  const aggregateStatus = wasAborted ? "aborted" : allPassed ? "passed" : "failed";
  const aggregate = {
    schemaVersion: REPORT_SCHEMA_VERSION,
    runner: "wgsextract-next-test-plan",
    mode,
    dryRun,
    allowNetwork,
    status: aggregateStatus,
    startedAt,
    finishedAt: new Date().toISOString(),
    durationMs: Date.now() - startedMs,
    plans: results.map((item) => ({
      id: item.report.plan.id,
      title: item.report.plan.title,
      status: item.report.status,
      durationMs: item.report.durationMs,
      summary: item.report.summary,
      network: item.report.network,
      reportPath: item.reportPath,
    })),
    error: wasAborted
      ? { name: "AbortError", code: "ERR_RUN_ABORTED", message: "Test plan run aborted" }
      : sharedStartupError,
  };

  let reportPath = null;
  if (resolvedOut) {
    const confinedReportPath = resolveOutputDir(path.join(resolvedOut, "report.json"), { cwd });
    await ensureConfinedDir(resolvedOut, { cwd });
    reportPath = await writeConfinedFile(confinedReportPath, `${JSON.stringify(aggregate, null, 2)}\n`, { cwd });
  }
  return { report: aggregate, reportPath, results };
}

async function main() {
  const controller = new AbortController();
  const handleSignal = () => {
    controller.abort();
  };
  process.once("SIGINT", handleSignal);
  process.once("SIGTERM", handleSignal);

  try {
    const args = parseRunnerArgs();
    if (args.help) {
      console.log(USAGE);
      return;
    }
    const outcome = args.all
      ? await runAllTestPlans({
          mode: args.mode,
          dryRun: args.dryRun,
          allowNetwork: args.allowNetwork,
          outDir: args.out,
          overrides: args.overrides,
          url: args.url,
          serverJson: args.serverJson,
          chromiumPath: args.chromium,
          signal: controller.signal,
        })
      : await runTestPlan({
          planPath: args.plan,
          mode: args.mode,
          dryRun: args.dryRun,
          allowNetwork: args.allowNetwork,
          outDir: args.out,
          overrides: args.overrides,
          url: args.url,
          serverJson: args.serverJson,
          chromiumPath: args.chromium,
          signal: controller.signal,
        });

    console.log(JSON.stringify(outcome.report, null, 2));
    if (outcome.report.status !== "passed") {
      process.exitCode = 1;
    }
  } catch (error) {
    const formatted = serializeError(error);
    console.error(`[${formatted.code}] ${formatted.message}`);
    process.exitCode = 1;
  } finally {
    process.off("SIGINT", handleSignal);
    process.off("SIGTERM", handleSignal);
  }
}

const isEntrypoint = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isEntrypoint) {
  await main();
}
