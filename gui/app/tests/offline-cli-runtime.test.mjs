import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync, lstatSync, realpathSync } from "node:fs";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { offlineCliAppDir } from "../scripts/offline-cli-runtime.mjs";

// The offline viewer and gene-page verifiers ran the bundle's wrapper with WGSEXTRACT_APP_DIR set to
// the checkout. The Windows wrapper refuses a runtime without setup's bin\wgsextract.cmd shim, so every
// viewer open reported headerToolMissing and #1158's memory proof never saw "Matched local reference".

const root = path.resolve(import.meta.dirname, "../../..");
const scripts = path.join(root, "gui/examples/WGSExtract/scripts");
const installed = existsSync(path.join(root, ".pixi/envs/default/conda-meta/pixi"));

function runInEnvironment(appDir, args, extraEnv = {}) {
  const [command, wrapperArgs] = process.platform === "win32"
    ? ["powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path.join(scripts, "windows/run-wgsextract-env.ps1")]]
    : ["sh", [path.join(scripts, "posix/run-wgsextract-env.sh")]];
  return new Promise((resolve) => {
    const child = execFile(command, [...wrapperArgs, ...args], { env: { ...process.env, WGSEXTRACT_APP_DIR: appDir, ...extraEnv }, timeout: 120_000 },
      (error, stdout, stderr) => resolve({ exitCode: error ? error.code : 0, stdout, stderr }));
    child.stdin.end();
  });
}

test("offline verifiers run the checkout's CLI through the bundle wrapper", {
  skip: !installed && "Needs the repo root's locked default Pixi environment.",
  timeout: 150_000,
}, async () => {
  const runtime = await offlineCliAppDir(root);
  try {
    const result = await runInEnvironment(runtime.appDir, ["python", "-c", "import sys, wgsextract_cli; print(sys.prefix)"]);
    assert.equal(result.exitCode, 0, result.stderr);
    assert.equal(realpathSync(result.stdout.trim()), realpathSync(path.join(root, ".pixi/envs/default")));
  } finally {
    await runtime.dispose();
  }
});

function activatedDev(appDir) {
  return { PIXI_IN_SHELL: "1", PIXI_ENVIRONMENT_NAME: "dev", PIXI_PROJECT_MANIFEST: path.join(appDir, "pixi.toml") };
}

test("the runtime requests default even from an activated dev shell", async (t) => {
  const home = await mkdtemp(path.join(tmpdir(), "wgse-activated-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const app = path.join(home, "app");
  const prefix = path.join(app, ".pixi/envs/default");
  await mkdir(path.join(prefix, "conda-meta"), { recursive: true });
  await writeFile(path.join(prefix, "conda-meta/pixi"), "{}");
  await writeFile(path.join(app, "pixi.toml"), "");
  await mkdir(path.join(home, "bin"));
  await writeFile(path.join(home, "bin/wgsextract.cmd"), "@echo off\r\n");
  const windows = process.platform === "win32";
  const pixi = path.join(home, windows ? "pixi.cmd" : "pixi");
  await writeFile(pixi, windows ? "@echo off\r\necho %*\r\n" : '#!/bin/sh\nprintf "%s\\n" "$*"\n', { mode: 0o755 });
  const env = { ...activatedDev(app), PIXI: pixi };
  const result = await runInEnvironment(app, ["python", "probe.py"], env);
  assert.equal(result.exitCode, 0, result.stderr);
  assert.equal(result.stdout.trim(), "run --no-install --frozen --environment default python probe.py");
  if (!windows) {
    // The capture helper reads shell-hook's output from stdin.
    await mkdir(path.join(prefix, "bin"));
    await writeFile(path.join(prefix, "bin/python"), "#!/bin/sh\ncat\n", { mode: 0o755 });
    const capture = await runInEnvironment(app, ["--cache-activation"], env);
    assert.equal(capture.exitCode, 0, capture.stderr);
    assert.equal(capture.stdout.trim(), "shell-hook --json --frozen --environment default");
  }
});

test("The runtime ignores an inherited activated Pixi environment", {
  skip: !installed && "Needs the locked default environment.",
  timeout: 150_000,
}, async () => {
  const runtime = await offlineCliAppDir(root);
  try {
    const result = await runInEnvironment(runtime.appDir,
      ["python", "-c", "import sys; print(sys.prefix)"],
      activatedDev(runtime.appDir));
    assert.equal(result.exitCode, 0, result.stderr);
    assert.equal(realpathSync(result.stdout.trim()), realpathSync(path.join(root, ".pixi/envs/default")));
  } finally { await runtime.dispose(); }
});

test("Windows offline runtime removes only its junction, never the checkout", {
  skip: process.platform !== "win32" && "Windows junction layout.",
}, async (t) => {
  const checkout = await mkdtemp(path.join(tmpdir(), "wgse-checkout-"));
  t.after(() => rm(checkout, { recursive: true, force: true }));
  await writeFile(path.join(checkout, "pixi.toml"), "");
  const runtime = await offlineCliAppDir(checkout);
  const home = path.dirname(runtime.appDir);
  assert.equal(lstatSync(runtime.appDir).isSymbolicLink(), true);
  assert.equal(existsSync(path.join(runtime.appDir, "pixi.toml")), true);
  assert.equal(existsSync(path.join(home, "bin", "wgsextract.cmd")), true);
  assert.equal(home.startsWith(`${root}${path.sep}`), false, "Keep the junction out of the repository.");
  await runtime.dispose();
  assert.equal(existsSync(home), false);
  assert.equal(existsSync(path.join(checkout, "pixi.toml")), true);
});

test("non-Windows verifiers keep using the checkout directly", async () => {
  const runtime = await offlineCliAppDir("/repo", "linux");
  assert.equal(runtime.appDir, "/repo");
  await runtime.dispose();
});
