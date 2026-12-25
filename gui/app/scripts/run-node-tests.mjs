import { spawn } from "node:child_process";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import testRuntime from "./node-test-runtime.json" with { type: "json" };
import { testConcurrencyArgs } from "./test-workers.mjs";

function discoverTests() {
  const testDir = fileURLToPath(new URL("../tests/", import.meta.url));
  const tests = readdirSync(testDir, { withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith(".test.mjs"))
    .map((entry) => path.join(testDir, entry.name))
    .sort();
  if (tests.length === 0) {
    throw new Error(`No *.test.mjs files found in ${testDir}`);
  }
  return tests;
}

const testTimeoutMs = 90_000;
const defaultWatchdogMs = 240_000;
const killEscalationMs = 5_000;
const forceExitAfterWatchdogMs = 10_000;

function parseArgs(argv) {
  let watchdogMs = defaultWatchdogMs;
  const files = [];
  const concurrency = [];
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--test-concurrency" || arg.startsWith("--test-concurrency=")) {
      concurrency.push(arg);
      if (arg === "--test-concurrency") {
        if (++index === argv.length) throw new Error("--test-concurrency needs a number");
        concurrency.push(argv[index]);
      }
      continue;
    }
    if (arg.startsWith("--watchdog-ms=")) {
      const value = Number(arg.slice("--watchdog-ms=".length));
      if (!Number.isFinite(value) || value <= 0) {
        throw new Error(`Invalid --watchdog-ms value: ${arg}`);
      }
      watchdogMs = Math.floor(value);
      continue;
    }
    files.push(arg);
  }
  return {
    watchdogMs,
    concurrency: testConcurrencyArgs(concurrency),
    tests: files.length > 0 ? files : discoverTests(),
  };
}

const { watchdogMs, tests, concurrency } = parseArgs(process.argv.slice(2));
// The app's data folder (from LOCALAPPDATA or XDG_DATA_HOME) holds the CLI runtime that uninstall tests remove,
// stopping whatever uses it. Tests get a throwaway one, so a test that forgets to isolate it can't touch the
// developer's own installed app.
const isolatedRoot = mkdtempSync(path.join(tmpdir(), "wgsextract-gui-tests-"));
const eventsFile = path.join(isolatedRoot, "test-events.ndjson");
function mergeEnvCaseInsensitive(baseEnv, overrides) {
  const overrideLower = new Set(Object.keys(overrides).map((key) => key.toLowerCase()));
  const merged = {};
  for (const [key, value] of Object.entries(baseEnv)) {
    if (!overrideLower.has(key.toLowerCase())) {
      merged[key] = value;
    }
  }
  return { ...merged, ...overrides };
}

const trackerPath = fileURLToPath(new URL("./node-test-tracker.mjs", import.meta.url));
const trackerURL = `${pathToFileURL(trackerPath).href}?events=${encodeURIComponent(eventsFile)}`;
const child = spawn(process.execPath, [
  "--test",
  ...concurrency,
  `--test-timeout=${testTimeoutMs}`,
  "--test-reporter=spec",
  "--test-reporter-destination=stdout",
  `--test-reporter=${trackerURL}`,
  "--test-reporter-destination=stdout",
  ...tests,
], {
  stdio: ["ignore", "pipe", "pipe"],
  windowsHide: true,
  env: mergeEnvCaseInsensitive(process.env, {
    // Node 25 enables native Web Storage. Browser fakes (including child
    // fixtures) own this boundary, as they do on the CI Node 24 runtime.
    NODE_OPTIONS: [process.env.NODE_OPTIONS ?? "", ...testRuntime.appNodeOptions].join(" ").trim(),
    LOCALAPPDATA: path.join(isolatedRoot, "LocalAppData"),
    XDG_DATA_HOME: path.join(isolatedRoot, "data"),
    WGSE_TEST_HANDLE_DUMP: path.join(isolatedRoot, "handle-dump.log"),
    // Disable PowerShell and .NET background startup hooks (telemetry, update checks,
    // diagnostics IPC sockets) that race or crash short-lived test subprocesses (#2774).
    POWERSHELL_TELEMETRY_OPTOUT: "1",
    POWERSHELL_UPDATECHECK: "Off",
    DOTNET_CLI_TELEMETRY_OPTOUT: "1",
    DOTNET_EnableDiagnostics: "0",
    DOTNET_NOLOGO: "1",
  }),
});

const stdout = [];
const stderr = [];
child.stdout.on("data", (chunk) => stdout.push(chunk));
child.stderr.on("data", (chunk) => stderr.push(chunk));

let timedOut = false;
let finished = false;
let cleanedUpRoot = false;
let killEscalationTimer;
let forceExitTimer;
let watchdogReport = "";

function canonicalPath(filePath) {
  const resolved = path.resolve(filePath);
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function displayFilePath(filePath) {
  const resolved = path.resolve(filePath);
  const relative = path.relative(process.cwd(), resolved);
  if (relative && !relative.startsWith("..") && !path.isAbsolute(relative)) {
    return relative;
  }
  return resolved;
}

function summarizeTrackedEvents(now = Date.now()) {
  let raw = "";
  try {
    raw = readFileSync(eventsFile, "utf8");
  } catch {
    return null;
  }
  const files = new Map();
  const ensureFile = (filePath, ts) => {
    const key = canonicalPath(filePath);
    let state = files.get(key);
    if (!state) {
      state = {
        displayFile: displayFilePath(filePath),
        startedAt: ts,
        finished: false,
        sawDequeue: false,
        inFlight: [],
        completedTests: 0,
        lastCompleted: null,
      };
      files.set(key, state);
    }
    return state;
  };
  let eventCount = 0;
  for (const line of raw.split("\n")) {
    if (!line.trim()) {
      continue;
    }
    let event;
    try {
      event = JSON.parse(line);
    } catch {
      continue;
    }
    if (!event || typeof event.file !== "string" || typeof event.name !== "string") {
      continue;
    }
    eventCount += 1;
    const ts = typeof event.ts === "number" ? event.ts : now;
    const nesting = typeof event.nesting === "number" ? event.nesting : 0;
    const state = ensureFile(event.file, ts);
    const isFileEvent = nesting === 0 && (
      event.name === event.file || canonicalPath(event.name) === canonicalPath(event.file)
    );
    if (isFileEvent) {
      if (event.type === "test:dequeue") {
        state.startedAt = ts;
      } else if (event.type === "test:complete") {
        state.finished = true;
        state.inFlight.length = 0;
      }
      continue;
    }
    const testKey = `${nesting}:${event.line ?? 0}:${event.name}`;
    const removeInFlight = () => {
      let index = state.inFlight.findIndex((item) => item.key === testKey);
      if (index < 0) {
        index = state.inFlight.findIndex((item) => item.name === event.name && item.nesting === nesting);
      }
      if (index >= 0) {
        state.inFlight.splice(index, 1);
      }
    };
    if (event.type === "test:dequeue") {
      state.sawDequeue = true;
      state.inFlight.push({ key: testKey, name: event.name, nesting, line: event.line, startedAt: ts });
    } else if (event.type === "test:start" && !state.sawDequeue) {
      state.inFlight.push({ key: testKey, name: event.name, nesting, line: event.line, startedAt: ts });
    } else if (event.type === "test:complete") {
      removeInFlight();
      state.completedTests += 1;
      state.lastCompleted = event.name;
    } else if (event.type === "test:pass" || event.type === "test:fail") {
      removeInFlight();
      if (!state.sawDequeue) {
        state.completedTests += 1;
        state.lastCompleted = event.name;
      }
    }
  }
  return { eventCount, files };
}

function watchdogDiagnostic(now = Date.now()) {
  const header = (
    `Node test runner watchdog timed out after ${watchdogMs}ms `
    + `(--test-timeout=${testTimeoutMs}).`
  );
  const summary = summarizeTrackedEvents(now);
  if (!summary || summary.eventCount === 0) {
    return `${header}\nNo live test events were recorded before timeout.\n`;
  }
  const allStates = [...summary.files.values()];
  const finishedFiles = allStates.filter((state) => state.finished);
  const unfinishedFiles = allStates.filter((state) => !state.finished);
  const lines = [
    header,
    `Progress: ${finishedFiles.length}/${tests.length} test files finished; ${unfinishedFiles.length} started file(s) still unfinished.`,
  ];
  if (unfinishedFiles.length === 0) {
    lines.push(
      finishedFiles.length >= tests.length
        ? `All ${tests.length} test files finished, but the node --test process did not exit (open handle or child process still alive).`
        : "No started file was unfinished at timeout; remaining files had not started yet.",
    );
    return `${lines.join("\n")}\n`;
  }
  for (const state of unfinishedFiles) {
    const elapsed = Math.max(0, now - state.startedAt);
    if (state.inFlight.length > 0) {
      lines.push(
        `Unfinished file: ${state.displayFile} (running ${elapsed}ms, ${state.completedTests} tests completed, ${state.inFlight.length} in flight):`,
      );
      for (const item of state.inFlight) {
        const testElapsed = Math.max(0, now - item.startedAt);
        const location = item.line ? ` (line ${item.line})` : "";
        lines.push(`  - in-flight test: "${item.name}"${location} (${testElapsed}ms)`);
      }
    } else if (state.completedTests > 0) {
      const last = state.lastCompleted ? ` (last completed: "${state.lastCompleted}")` : "";
      lines.push(
        `Unfinished file: ${state.displayFile} (running ${elapsed}ms): 0 tests in flight — file finished all ${state.completedTests} tests${last} and hung on an open handle at process exit!`,
      );
    } else {
      lines.push(
        `Unfinished file: ${state.displayFile} (running ${elapsed}ms): 0 tests started — file hung during top-level import or setup!`,
      );
    }
  }
  try {
    const dump = readFileSync(path.join(isolatedRoot, "handle-dump.log"), "utf8").trim();
    if (dump) {
      lines.push("Active handle dump captured after test completion:");
      lines.push(dump);
    }
  } catch {
    // No handle dump file was written.
  }
  return `${lines.join("\n")}\n`;
}

function captureWatchdogReport() {
  if (!cleanedUpRoot) {
    watchdogReport = watchdogDiagnostic();
  }
  return watchdogReport || watchdogDiagnostic();
}

function cleanupIsolatedRoot() {
  if (cleanedUpRoot) {
    return;
  }
  cleanedUpRoot = true;
  try {
    rmSync(isolatedRoot, { recursive: true, force: true, maxRetries: 3 });
  } catch (error) {
    // A file Windows still holds open must not hide the results or change the outcome.
    console.warn(`Could not remove the tests' app data folder ${isolatedRoot}: ${error.message}`);
  }
}

function clearTimers() {
  clearTimeout(watchdogTimer);
  clearTimeout(killEscalationTimer);
  clearTimeout(forceExitTimer);
}

function terminateChildTree() {
  if (process.platform === "win32" && child.pid != null) {
    const killer = spawn("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], {
      stdio: "ignore",
      windowsHide: true,
    });
    killer.on("error", () => {});
    killer.unref();
  }
  try {
    child.kill("SIGTERM");
  } catch {
    // Already exited.
  }
  if (process.platform !== "win32") {
    killEscalationTimer = setTimeout(() => {
      try {
        child.kill("SIGKILL");
      } catch {
        // Already exited.
      }
    }, killEscalationMs);
    killEscalationTimer.unref();
  }
}

const watchdogTimer = setTimeout(() => {
  if (finished) {
    return;
  }
  timedOut = true;
  captureWatchdogReport();
  terminateChildTree();
  forceExitTimer = setTimeout(async () => {
    if (finished) {
      return;
    }
    finished = true;
    process.off("SIGINT", forwardSignal);
    process.off("SIGTERM", forwardSignal);
    const diagnostic = captureWatchdogReport();
    cleanupIsolatedRoot();
    const stdoutText = Buffer.concat(stdout).toString("utf8");
    const stderrText = Buffer.concat(stderr).toString("utf8");
    await writeBufferedOutput(stdoutText, `${stderrText}${diagnostic}`);
    process.exit(1);
  }, forceExitAfterWatchdogMs);
  forceExitTimer.unref();
}, watchdogMs);
watchdogTimer.unref();

const forwardSignal = (signal) => child.kill(signal);
process.on("SIGINT", forwardSignal);
process.on("SIGTERM", forwardSignal);

child.on("close", async (code, signal) => {
  clearTimers();
  if (finished) {
    return;
  }
  finished = true;
  process.off("SIGINT", forwardSignal);
  process.off("SIGTERM", forwardSignal);
  const diagnostic = timedOut ? captureWatchdogReport() : "";
  cleanupIsolatedRoot();
  const stdoutText = Buffer.concat(stdout).toString("utf8");
  const stderrText = Buffer.concat(stderr).toString("utf8");
  if (timedOut) {
    process.exitCode = 1;
    await writeBufferedOutput(stdoutText, `${stderrText}${diagnostic}`);
    return;
  }
  if (signal) {
    await writeBufferedOutput(stdoutText, stderrText);
    process.kill(process.pid, signal);
    return;
  }
  // Let buffered output drain before exiting; Node's reporter puts the failure stacks last.
  process.exitCode = code ?? 1;
  if (code === 0) {
    console.log(successSummary(stdoutText));
  } else {
    await writeBufferedOutput(stdoutText, stderrText);
  }
});

child.on("error", (error) => {
  clearTimers();
  if (finished) {
    return;
  }
  finished = true;
  cleanupIsolatedRoot();
  console.error(error);
  process.exitCode = 1;
});

function successSummary(output) {
  const total = output.match(/tests\s+(\d+)/)?.[1];
  const passed = output.match(/pass\s+(\d+)/)?.[1];
  const skipped = output.match(/skipped\s+(\d+)/)?.[1];
  const duration = output.match(/duration_ms\s+([\d.]+)/)?.[1];
  const parts = [];
  if (passed) {
    parts.push(`${passed} passed`);
  }
  if (skipped && skipped !== "0") {
    parts.push(`${skipped} skipped`);
  }
  if (total) {
    parts.push(`${total} total`);
  }
  if (duration) {
    parts.push(`${Math.round(Number(duration))}ms`);
  }
  return parts.length > 0 ? `Node tests passed (${parts.join(", ")}).` : "Node tests passed.";
}

function writeBufferedOutput(stdoutText, stderrText) {
  return Promise.all([
    stdoutText && new Promise((resolve) => process.stdout.write(stdoutText, resolve)),
    stderrText && new Promise((resolve) => process.stderr.write(stderrText, resolve)),
  ]);
}
