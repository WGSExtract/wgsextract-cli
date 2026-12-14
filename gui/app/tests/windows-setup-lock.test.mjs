import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

// Setup installs the CLI runtime holding .setup.lock, and the launcher takes it to finish a Setup an update
// interrupted. Installing an update while Setup ran left the updated app's Setup failing within a second:
// "Cannot lock WGS Extract CLI setup ... being used by another process", with nothing it could do about it.

const windowsScripts = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../examples/WGSExtract/scripts/windows");
const setupScript = path.join(windowsScripts, "setup-wgsextract-pixi.ps1");
const skip = process.platform !== "win32" && "Windows PowerShell scripts";

async function installDir(t) {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-lock-"));
  const holders = [];
  t.after(async () => {
    // The holders keep the lock file open, so they end before the folder is removed.
    await Promise.all(holders.map((pid) => new Promise((resolve) => execFile("taskkill.exe", ["/PID", String(pid), "/T", "/F"], () => resolve()))));
    await rm(root, { recursive: true, force: true, maxRetries: 5 });
  });
  const dir = path.join(root, "runtime", "wgsextract-cli");
  await mkdir(dir, { recursive: true });
  return { root, dir, holders };
}

/** Takes the lock as Setup does, from a driver that dot-sources the real script. */
async function openLock(root, dir, timeoutSeconds) {
  const driver = path.join(root, "take-lock.ps1");
  await writeFile(driver, `
$ErrorActionPreference = 'Stop'
. '${path.join(windowsScripts, "setup-transaction.ps1").replaceAll("'", "''")}'
$lock = Open-AppSetupLock $env:TEST_INSTALL_DIR
Write-Host 'locked'
$lock.Dispose()
`);
  const env = { ...process.env, TEST_INSTALL_DIR: dir, WGSEXTRACT_SETUP_LOCK_TIMEOUT_SECONDS: String(timeoutSeconds) };
  return new Promise((resolve) => {
    execFile("powershell.exe", ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", driver], { env, timeout: 90_000 },
      (error, stdout, stderr) => resolve({ exitCode: error ? error.code : 0, stdout, stderr }));
  });
}

/**
 * A PowerShell process that holds the lock, looks like this bundle's Setup (its command line names the setup
 * script), and says when it has the lock. With `orphan`, its parent exits at once, as an app replaced by an update.
 */
async function holdLock({ root, dir, holders }, { seconds, orphan = false }) {
  const ready = path.join(root, "held.txt");
  const pidFile = path.join(root, "held.pid");
  const holder = path.join(root, "hold-lock.ps1");
  await writeFile(holder, `
param([string]$SetupScript)
$f = [IO.File]::Open('${path.join(dir, ".setup.lock")}', 'OpenOrCreate', 'ReadWrite', 'None')
Set-Content -LiteralPath '${pidFile}' $PID
Set-Content -LiteralPath '${ready}' ok
Start-Sleep -Seconds ${seconds}
`);
  // The setup script's path as an argument puts it on the holder's command line.
  const holderArgs = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", holder, setupScript];
  if (orphan) {
    const launcher = path.join(root, "launch-holder.ps1");
    await writeFile(launcher, `Start-Process -WindowStyle Hidden powershell.exe -ArgumentList (@(${holderArgs.map((arg) => `'"${arg}"'`).join(",")}) -join ' ')\n`);
    await new Promise((resolve) => execFile("powershell.exe", ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", launcher], () => resolve()));
  } else {
    spawn("powershell.exe", holderArgs, { stdio: "ignore" });
  }
  const deadline = Date.now() + 30_000;
  while (true) {
    try {
      const pid = Number((await readFile(pidFile, "utf8")).trim());
      await readFile(ready, "utf8");
      holders.push(pid);
      return { pid };
    } catch {
      assert.ok(Date.now() < deadline, "the holder did not take the lock");
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
}

function alive(pid) {
  if (!Number.isInteger(pid) || pid <= 1 || pid > 0x7fffffff) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

test("a lock file left by a Setup that has exited does not block Setup", { skip }, async (t) => {
  const workspace = await installDir(t);
  const { root, dir } = workspace;
  await writeFile(path.join(dir, ".setup.lock"), "");

  const result = await openLock(root, dir, 5);

  assert.equal(result.exitCode, 0, result.stderr);
  assert.match(result.stdout, /locked/);
  assert.doesNotMatch(result.stdout, /Waiting/);
});

test("Setup waits for a Setup that is still running instead of failing at once", { skip }, async (t) => {
  const workspace = await installDir(t);
  const { root, dir } = workspace;
  await holdLock(workspace, { seconds: 4 });

  const result = await openLock(root, dir, 60);

  assert.equal(result.exitCode, 0, result.stderr);
  assert.match(result.stdout, /Waiting for another WGS Extract CLI Setup to finish/);
  assert.match(result.stdout, /locked/);
});

test("a Setup left running by an app an update replaced is stopped, and Setup goes on", { skip }, async (t) => {
  const workspace = await installDir(t);
  const { root, dir } = workspace;
  const { pid } = await holdLock(workspace, { seconds: 120, orphan: true });

  const result = await openLock(root, dir, 60);

  assert.equal(result.exitCode, 0, result.stderr);
  assert.match(result.stdout, new RegExp(`Stopping the WGS Extract CLI Setup \\(process ${pid}\\)`));
  assert.match(result.stdout, /locked/);
  assert.equal(alive(pid), false);
});

test("a Setup still held after the wait says what to do", { skip }, async (t) => {
  const workspace = await installDir(t);
  const { root, dir } = workspace;
  const { pid } = await holdLock(workspace, { seconds: 120 });

  const result = await openLock(root, dir, 2);

  assert.notEqual(result.exitCode, 0);
  assert.match(result.stderr, new RegExp(`another Setup \\(process ${pid}\\) is still using`));
  assert.match(result.stderr, /then run Setup again/);
  assert.ok(alive(pid), "a Setup whose app is still running is not stopped");
});
