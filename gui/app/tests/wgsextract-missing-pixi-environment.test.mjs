import assert from "node:assert/strict";
import { execFile, execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

// Setup installs WGS Extract's Pixi environments under %LOCALAPPDATA%\WGSExtractPixi\envs, outside the
// workspace that records setup as done. When setup ran where Windows keeps AppData\Local apart (another
// account, an MSIX app's sandbox), every page's data source failed with "python: command not found" /
// "wgsextract: command not found" and Pixi's task list, and nothing said to run setup again.

const windowsScripts = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../examples/WGSExtract/scripts/windows");
const skip = process.platform !== "win32" && "Windows PowerShell scripts";

/** A workspace whose setup finished, with its environments in a folder named with brackets and an accent. */
async function setUpWorkspace(root) {
  const runtime = path.join(root, "wgs extract", "runtime", "wgsextract-cli");
  const appDir = path.join(runtime, "app");
  const envsDir = path.join(root, "Dåta [D]", "WGSExtractPixi", "envs");
  await mkdir(path.join(appDir, ".pixi"), { recursive: true });
  await mkdir(path.join(runtime, "bin"), { recursive: true });
  await mkdir(envsDir, { recursive: true });
  await writeFile(path.join(appDir, "pixi.toml"), "");
  await writeFile(path.join(runtime, "bin", "wgsextract.cmd"), "@echo off\r\n");
  await writeFile(path.join(appDir, ".pixi", "config.toml"), `detached-environments = '${envsDir}' # set by setup\n`);
  // Another checkout's environments in the same folder don't count, nor does an unreadable record.
  await installEnvironment(envsDir, "wgsextract-cli-2", path.join(root, "other checkout", "pixi.toml"));
  const unreadable = path.join(envsDir, "wgsextract-cli-3", "envs", "default", "conda-meta");
  await mkdir(unreadable, { recursive: true });
  await writeFile(path.join(unreadable, "pixi"), "{ not json");

  const log = path.join(root, "pixi-calls.log");
  const pixi = path.join(root, "pixi.cmd");
  await writeFile(pixi, `@echo off\r\n>> "${log}" echo %*\r\nexit /b 0\r\n`);
  return { appDir, envsDir, log, pixi };
}

async function installEnvironment(envsDir, project, manifest) {
  const prefix = path.join(envsDir, project, "envs", "default");
  const meta = path.join(prefix, "conda-meta");
  await mkdir(meta, { recursive: true });
  await writeFile(path.join(meta, "pixi"), JSON.stringify({ manifest_path: manifest, environment_name: "default" }));
  return prefix;
}

function runInEnvironment(workspace, args, { dataSource, explicitPixi = true, extraEnv = {} }) {
  const env = { ...process.env, PIXI: workspace.pixi, WGSEXTRACT_APP_DIR: workspace.appDir, ...extraEnv };
  if (!explicitPixi) {
    delete env.PIXI;
    for (const key of Object.keys(env)) {
      if (key.toLowerCase() === "path") env[key] = path.dirname(workspace.pixi) + path.delimiter + env[key];
    }
  }
  delete env.WGSEXTRACT_GUI_DATA_SOURCE;
  if (dataSource) {
    env.WGSEXTRACT_GUI_DATA_SOURCE = "1";
  }
  return new Promise((resolve) => {
    const child = execFile("powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path.join(windowsScripts, "run-wgsextract-env.ps1"), ...args], { env, timeout: 60_000 },
      (error, stdout, stderr) => resolve({ exitCode: error ? error.code : 0, stdout, stderr }));
    // As the app runs data sources: with nothing on stdin, which PowerShell would otherwise wait on.
    child.stdin.end();
  });
}

test("#1506 the detached runtime launches its own Python directly and still forwards stdin", { skip }, async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-envs-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = await setUpWorkspace(root);
  const prefix = await installEnvironment(workspace.envsDir, "wgsextract-cli-1", path.join(workspace.appDir, "pixi.toml"));
  await writeFile(path.join(workspace.appDir, ".pixi", "wgsextract-activation.json"), "{}");
  const env = {
    ...process.env,
    WGSEXTRACT_APP_DIR: workspace.appDir,
    WGSEXTRACT_TEST_LAUNCHER: path.join(windowsScripts, "run-wgsextract-env.ps1"),
    WGSEXTRACT_TEST_PYTHON: path.join(prefix, "python.exe"),
    WGSEXTRACT_TEST_STUB: path.join(root, "test-cli.exe"),
    WGSEXTRACT_FORWARD_STDIN: "1",
  };
  delete env.PIXI;
  const driver = path.join(root, "exercise launch.ps1");
  await writeFile(driver, `
$ErrorActionPreference = 'Stop'
Add-Type -OutputAssembly $env:WGSEXTRACT_TEST_STUB -OutputType ConsoleApplication -TypeDefinition @'
using System;
class TestCli {
    static int Main(string[] args) {
        Console.WriteLine(args[args.Length - 1]);
        Console.WriteLine(Console.ReadLine());
        return 23;
    }
}
'@
Move-Item -LiteralPath $env:WGSEXTRACT_TEST_STUB -Destination $env:WGSEXTRACT_TEST_PYTHON
'a piped value' | & $env:WGSEXTRACT_TEST_LAUNCHER wgsextract 'argument with spaces'
exit $LASTEXITCODE
`);
  const result = await new Promise((resolve) => {
    execFile("powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", driver], { env, timeout: 60_000 },
      (error, stdout, stderr) => resolve({ exitCode: error ? error.code : 0, stdout, stderr }));
  });
  assert.equal(result.exitCode, 23, result.stderr);
  assert.deepEqual(result.stdout.trim().split(/\r?\n/), ["argument with spaces", "a piped value"]);
});

async function pixiCalls(workspace) {
  return existsSync(workspace.log) ? (await readFile(workspace.log, "utf8")).trim().split(/\r?\n/) : [];
}

test("a data source says to run setup again when this account has no WGS Extract environment", { skip }, async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-envs-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = await setUpWorkspace(root);

  const result = await runInEnvironment(workspace, ["python", "-c", "pass"], { dataSource: true });

  assert.equal(result.exitCode, 127);
  assert.match(result.stderr, /Run Setup again/);
  // Windows PowerShell writes stderr in the console's code page, so only the ASCII end of the folder is compared.
  assert.ok(result.stderr.includes(path.join("WGSExtractPixi", "envs")), result.stderr);
  assert.deepEqual(await pixiCalls(workspace), [], "nothing runs in a missing environment");
});

test("an environment whose install didn't finish counts as missing", { skip }, async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-envs-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = await setUpWorkspace(root);
  // Not detached: the environment is in the workspace, and Pixi writes conda-meta\pixi last.
  await writeFile(path.join(workspace.appDir, ".pixi", "config.toml"), "");
  await mkdir(path.join(workspace.appDir, ".pixi", "envs", "default", "conda-meta"), { recursive: true });

  const result = await runInEnvironment(workspace, ["python", "-c", "pass"], { dataSource: true });

  assert.equal(result.exitCode, 127);
  assert.match(result.stderr, /Run Setup again/);
  assert.deepEqual(await pixiCalls(workspace), []);
});

test("data sources run in the environment setup installed for this workspace", { skip }, async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-envs-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = await setUpWorkspace(root);
  await installEnvironment(workspace.envsDir, "wgsextract-cli-1", path.join(workspace.appDir, "pixi.toml"));

  const result = await runInEnvironment(workspace, ["wgsextract", "ref", "list"], { dataSource: true, explicitPixi: false });

  assert.equal(result.exitCode, 0, result.stderr);
  assert.deepEqual(await pixiCalls(workspace), ["run --no-install --frozen --environment default wgsextract ref list"]);
});

test("an environment set up from a packaged (MSIX) app counts for the AppData\\Local path that app saw", { skip }, async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-envs-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = await setUpWorkspace(root);
  // Windows keeps a packaged app's %LOCALAPPDATA%\X in Packages\<package>\LocalCache\Local\X, and Pixi
  // records that path. Another folder in the package doesn't count.
  const packaged = path.join(root, "Packages", "Claude_pzs8sxrjxfjjc", "LocalCache", "Local");
  await installEnvironment(workspace.envsDir, "wgsextract-cli-4", path.join(packaged, "other checkout", "pixi.toml"));
  const options = { dataSource: true, explicitPixi: false, extraEnv: { LOCALAPPDATA: root } };

  const missing = await runInEnvironment(workspace, ["wgsextract", "ref", "list"], options);
  assert.equal(missing.exitCode, 127);
  assert.match(missing.stderr, /Run Setup again/);

  await installEnvironment(workspace.envsDir, "wgsextract-cli-1", path.join(packaged, path.relative(root, workspace.appDir), "pixi.toml"));
  const result = await runInEnvironment(workspace, ["wgsextract", "ref", "list"], options);

  assert.equal(result.exitCode, 0, result.stderr);
  assert.deepEqual(await pixiCalls(workspace), ["run --no-install --frozen --environment default wgsextract ref list"]);
});

test("#1052 actions refuse missing environments instead of running host programs", { skip }, async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-envs-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = await setUpWorkspace(root);

  const result = await runInEnvironment(workspace, ["wgsextract", "inspect"], { dataSource: false });

  assert.equal(result.exitCode, 127);
  assert.match(result.stderr, /Run Setup again/);
  assert.deepEqual(await pixiCalls(workspace), []);
});
