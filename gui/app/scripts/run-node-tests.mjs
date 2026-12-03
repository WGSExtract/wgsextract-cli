import { spawn } from "node:child_process";
import { mkdtempSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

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

const tests = process.argv.length > 2 ? process.argv.slice(2) : discoverTests();
// The app's data folder (from LOCALAPPDATA or XDG_DATA_HOME) holds the CLI runtime that uninstall tests remove,
// stopping whatever uses it. Tests get a throwaway one, so a test that forgets to isolate it can't touch the
// developer's own installed app.
const isolatedRoot = mkdtempSync(path.join(tmpdir(), "wgsextract-gui-tests-"));
const child = spawn(process.execPath, ["--test", "--test-timeout=240000", ...tests], {
  stdio: ["ignore", "pipe", "pipe"],
  windowsHide: true,
  env: {
    ...process.env,
    LOCALAPPDATA: path.join(isolatedRoot, "LocalAppData"),
    XDG_DATA_HOME: path.join(isolatedRoot, "data"),
  },
});

const stdout = [];
const stderr = [];
child.stdout.on("data", (chunk) => stdout.push(chunk));
child.stderr.on("data", (chunk) => stderr.push(chunk));

const forwardSignal = (signal) => child.kill(signal);
process.on("SIGINT", forwardSignal);
process.on("SIGTERM", forwardSignal);

child.on("close", async (code, signal) => {
  process.off("SIGINT", forwardSignal);
  process.off("SIGTERM", forwardSignal);
  try {
    rmSync(isolatedRoot, { recursive: true, force: true, maxRetries: 3 });
  } catch (error) {
    // A file Windows still holds open must not hide the results or change the outcome.
    console.warn(`Could not remove the tests' app data folder ${isolatedRoot}: ${error.message}`);
  }
  const stdoutText = Buffer.concat(stdout).toString("utf8");
  const stderrText = Buffer.concat(stderr).toString("utf8");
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
