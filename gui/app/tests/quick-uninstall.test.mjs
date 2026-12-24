import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import { chmod, mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { findExecutableOnPath } from "./support/path-lookup.mjs";

const packageScript = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../tools/packaging/windows/package_tauri.ps1");
const pwsh = ["pwsh", "powershell.exe"]
  .map((shell) => findExecutableOnPath(shell, { directExec: true }))
  .find(Boolean);

// Generates the release's quick-uninstall script with package_tauri.ps1's own function and runs it whole.
// Get-CimInstance is stubbed out everywhere so the script finds no processes to stop. On Windows the real
// one matches every command line containing "WGSExtract", which includes anything run from a
// wgsextract-cli checkout: this test's own runner, the dev app and the developer's shell (and agent) sessions.
const runner = `
$ErrorActionPreference = "Stop"
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:PACKAGE_SCRIPT, [ref]$null, [ref]$null)
foreach ($name in "ConvertTo-PowerShellLiteral", "New-QuickUninstallScript") {
    . ([scriptblock]::Create($ast.Find({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $true).Extent.Text))
}
function Get-CimInstance { }
# The machine's own Apps entries and uninstallers are never read or run: TEST_REGISTERED_INSTALL stands
# for the folder a user chose in the installer, and each uninstaller run is logged to TEST_UNINSTALL_LOG.
function Get-ItemProperty {
    [CmdletBinding()] param([string]$LiteralPath)
    if ($env:TEST_REGISTERED_INSTALL -and $LiteralPath -eq "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\WGSExtract") {
        [pscustomobject]@{ InstallLocation = '"' + $env:TEST_REGISTERED_INSTALL + '"' }
    }
}
function Start-Process {
    [CmdletBinding()] param([string]$FilePath, [string[]]$ArgumentList, [switch]$Wait, [switch]$PassThru, [string]$WindowStyle)
    if ($env:TEST_UNINSTALL_LOG) { Add-Content -LiteralPath $env:TEST_UNINSTALL_LOG -Value $FilePath }
    if ($env:TEST_PARTIAL_UNINSTALL -and $ArgumentList[-1] -eq "_?=$env:TEST_REGISTERED_INSTALL") {
        return [pscustomobject]@{ ExitCode = 2 }
    }
    [pscustomobject]@{ ExitCode = 0 }
}
$quick = New-QuickUninstallScript -InstallerName "WGSExtract_1.0.0_x64-setup.exe" -AppName "WGSExtract" -AppVersion "1.0.0" -AppIdentifier "test.quick.uninstall"
$expectedHome = [System.IO.Path]::GetFullPath($env:TEST_EXPECTED_HOME).TrimEnd('\\', '/')
$resolvedHome = [System.IO.Path]::GetFullPath($HOME).TrimEnd('\\', '/')
if (-not [string]::Equals($resolvedHome, $expectedHome, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to run quick uninstall: PowerShell HOME ($resolvedHome) does not match fixture root ($expectedHome)."
}
& ([scriptblock]::Create($quick.contents))
`;

const PWSH_STARTUP_ISOLATION_ENV = {
  POWERSHELL_TELEMETRY_OPTOUT: "1",
  POWERSHELL_UPDATECHECK: "Off",
  DOTNET_CLI_TELEMETRY_OPTOUT: "1",
  DOTNET_EnableDiagnostics: "0",
  DOTNET_NOLOGO: "1",
};

function mergeEnv(baseEnv, overrides, platform = process.platform) {
  const result = { ...baseEnv };
  if (platform === "win32") {
    const overrideKeys = new Set(Object.keys(overrides).map((key) => key.toUpperCase()));
    for (const key of Object.keys(result)) {
      if (overrideKeys.has(key.toUpperCase())) {
        delete result[key];
      }
    }
  }
  return { ...result, ...overrides };
}

function homeEnvForRoot(root) {
  const driveMatch = /^([A-Za-z]:)(.*)$/.exec(root);
  return {
    HOME: root,
    USERPROFILE: root,
    HOMEDRIVE: driveMatch ? driveMatch[1] : "",
    HOMEPATH: driveMatch ? (driveMatch[2] || "\\") : root,
    TEST_EXPECTED_HOME: root,
  };
}

function quickUninstallEnv(root, env = {}, { baseEnv = process.env, platform = process.platform } = {}) {
  const join = platform === "win32" ? path.win32.join : path.posix.join;
  const tmpDir = join(root, "tmp");
  return mergeEnv(baseEnv, {
    ...PWSH_STARTUP_ISOLATION_ENV,
    PACKAGE_SCRIPT: packageScript,
    ...homeEnvForRoot(root),
    LOCALAPPDATA: join(root, "LocalAppData"),
    XDG_DATA_HOME: join(root, "data"),
    XDG_CONFIG_HOME: join(root, "config"),
    XDG_CACHE_HOME: join(root, "cache"),
    DOTNET_CLI_HOME: join(root, "dotnet"),
    DOTNET_BUNDLE_EXTRACT_BASE_DIR: join(root, "dotnet-extract"),
    TMPDIR: tmpDir,
    TEMP: tmpDir,
    TMP: tmpDir,
    APPDATA: join(root, "Roaming"),
    PUBLIC: join(root, "Public"),
    TEST_REGISTERED_INSTALL: "",
    TEST_UNINSTALL_LOG: join(root, "uninstallers.log"),
    ...env,
  }, platform);
}

function formatPwshFailure(result) {
  const code = result.code ?? result.error?.code ?? null;
  const signal = result.signal ?? result.error?.signal ?? null;
  const stdout = (result.stdout ?? "").trim();
  const stderr = (result.stderr ?? "").trim();
  const lines = [
    `pwsh failed (code=${code}, signal=${signal})`,
    `stdout: ${stdout || "<empty>"}`,
    `stderr: ${stderr || "<empty>"}`,
  ];
  if (code === null && signal === null && result.error?.message) {
    lines.push(`error: ${result.error.message}`);
  }
  return lines.join("\n");
}

/** Runs the quick uninstall with a home, app data and Apps entries all under root. */
async function runQuickUninstall(root, env = {}) {
  const canonicalRoot = await realpath(root);
  const runEnv = quickUninstallEnv(canonicalRoot, env);
  await mkdir(runEnv.TMPDIR, { recursive: true });
  return new Promise((resolve) => {
    execFile(pwsh, ["-NoProfile", "-NonInteractive", "-Command", runner], {
      env: runEnv,
      timeout: 60_000,
    }, (error, stdout, stderr) => {
      const out = stdout ?? "";
      const err = stderr ?? "";
      resolve({
        error,
        code: error ? (error.code ?? null) : 0,
        signal: error?.signal ?? null,
        stdout: out,
        stderr: err,
        output: `${out}${err}`,
      });
    });
  });
}

// Keep top-level tests sequential: overlapping pwsh (.NET/CoreCLR) cold startups intermittently SIGSEGV on ARM64 runners (#1831, #2774).
test("the quick uninstall runs the uninstaller of an app installed outside AppData", { skip: !pwsh && "needs PowerShell" }, async (t) => {
  const root = await realpath(await mkdtemp(path.join(tmpdir(), "wgsextract-gui-quick-uninstall-")));
  t.after(() => rm(root, { recursive: true, force: true }));
  // The folder a user chose in the installer's wizard, on another drive and with a space in it.
  const installed = path.join(root, "D drive", "My Apps", "WGSExtract");
  await mkdir(installed, { recursive: true });
  await writeFile(path.join(installed, "uninstall.exe"), "");
  await writeFile(path.join(installed, "notes.txt"), "the user's own file");

  const result = await runQuickUninstall(root, { TEST_REGISTERED_INSTALL: installed });

  assert.equal(result.error, null, formatPwshFailure(result));
  const ran = (await readFile(path.join(root, "uninstallers.log"), "utf8")).trim().split(/\r?\n/);
  assert.deepEqual(ran, [path.join(installed, "uninstall.exe")]);
  // Only the app's own uninstaller removes a chosen folder, as it may hold other files.
  assert.equal(await readFile(path.join(installed, "notes.txt"), "utf8"), "the user's own file");
});

test("quick uninstall propagates partial removal and preserves retry files", { skip: !pwsh && "needs PowerShell" }, async (t) => {
  const root = await realpath(await mkdtemp(path.join(tmpdir(), "wgsextract-gui-quick-uninstall-")));
  t.after(() => rm(root, { recursive: true, force: true }));
  const installed = path.join(root, "My Apps", "WGSExtract");
  const data = path.join(root, "LocalAppData", "WGSExtract-gui");
  for (const dir of [installed, data]) await mkdir(dir, { recursive: true });
  await writeFile(path.join(installed, "uninstall.exe"), "");
  await writeFile(path.join(data, "settings.json"), "{}");
  const result = await runQuickUninstall(root, { TEST_REGISTERED_INSTALL: installed, TEST_PARTIAL_UNINSTALL: "1" });
  assert.equal(result.code, 2, formatPwshFailure(result));
  assert.ok(existsSync(path.join(data, "settings.json")));
});

test("PR #531 review: the quick uninstall deletes the app's data but keeps a workspace in it", { skip: !pwsh && "needs PowerShell" }, async (t) => {
  const root = await realpath(await mkdtemp(path.join(tmpdir(), "wgsextract-gui-quick-uninstall-")));
  t.after(() => rm(root, { recursive: true, force: true }));
  const localAppData = path.join(root, "LocalAppData");
  const appData = path.join(localAppData, "test.quick.uninstall");
  const workspace = path.join(appData, "BundleWorkspaces", "wgs-extract");
  const notWorkspace = path.join(appData, "BundleWorkspaces", "spoofed");
  await mkdir(path.join(workspace, "reference"), { recursive: true });
  await writeFile(path.join(workspace, ".bundle-workspace"), "WGS Extract GUI workspace\n");
  // One made by a release up to 0.8.7, with the older marker.
  const oldWorkspace = path.join(appData, "BundleWorkspaces", "older");
  await mkdir(oldWorkspace, { recursive: true });
  await writeFile(path.join(oldWorkspace, ".bundle-workspace"), "GUI for CLI bundle workspace\n");
  await writeFile(path.join(workspace, "reference", "hg38.fa"), "the user's library");
  await mkdir(notWorkspace, { recursive: true });
  await writeFile(path.join(notWorkspace, ".bundle-workspace"), "something else\n");
  await writeFile(path.join(appData, "settings.json"), "{}");
  await mkdir(path.join(appData, "EBWebView"), { recursive: true });
  await mkdir(path.join(localAppData, "WGSExtract"), { recursive: true });

  const result = await runQuickUninstall(root);

  assert.equal(result.error, null, formatPwshFailure(result));
  assert.match(result.output, /Quick uninstall complete/);
  assert.equal(await readFile(path.join(workspace, "reference", "hg38.fa"), "utf8"), "the user's library");
  assert.ok(existsSync(path.join(oldWorkspace, ".bundle-workspace")));
  for (const removed of [notWorkspace, path.join(appData, "settings.json"), path.join(appData, "EBWebView"), path.join(localAppData, "WGSExtract")]) {
    assert.equal(existsSync(removed), false, removed);
  }
});

test("quickUninstallEnv isolates PowerShell, XDG, temp, and .NET state under the fixture root", () => {
  const posixRoot = "/private/var/folders/test/root";
  const posixEnv = quickUninstallEnv(posixRoot, { TEST_REGISTERED_INSTALL: "/tmp/app" }, {
    baseEnv: {
      PATH: "/usr/bin",
      XDG_CONFIG_HOME: "/shared/config",
      XDG_CACHE_HOME: "/shared/cache",
      XDG_DATA_HOME: "/shared/data",
      TMPDIR: "/shared/tmp",
      DOTNET_CLI_HOME: "/shared/dotnet",
      DOTNET_BUNDLE_EXTRACT_BASE_DIR: "/shared/extract",
      POWERSHELL_TELEMETRY_OPTOUT: "0",
      POWERSHELL_UPDATECHECK: "Default",
      DOTNET_EnableDiagnostics: "1",
    },
    platform: "darwin",
  });
  assert.equal(posixEnv.HOME, posixRoot);
  assert.equal(posixEnv.TEST_EXPECTED_HOME, posixRoot);
  assert.equal(posixEnv.XDG_CONFIG_HOME, path.posix.join(posixRoot, "config"));
  assert.equal(posixEnv.XDG_CACHE_HOME, path.posix.join(posixRoot, "cache"));
  assert.equal(posixEnv.XDG_DATA_HOME, path.posix.join(posixRoot, "data"));
  assert.equal(posixEnv.TMPDIR, path.posix.join(posixRoot, "tmp"));
  assert.equal(posixEnv.TEMP, path.posix.join(posixRoot, "tmp"));
  assert.equal(posixEnv.TMP, path.posix.join(posixRoot, "tmp"));
  assert.equal(posixEnv.DOTNET_CLI_HOME, path.posix.join(posixRoot, "dotnet"));
  assert.equal(posixEnv.DOTNET_BUNDLE_EXTRACT_BASE_DIR, path.posix.join(posixRoot, "dotnet-extract"));
  assert.equal(posixEnv.POWERSHELL_TELEMETRY_OPTOUT, "1");
  assert.equal(posixEnv.POWERSHELL_UPDATECHECK, "Off");
  assert.equal(posixEnv.DOTNET_CLI_TELEMETRY_OPTOUT, "1");
  assert.equal(posixEnv.DOTNET_EnableDiagnostics, "0");
  assert.equal(posixEnv.DOTNET_NOLOGO, "1");
  assert.equal(posixEnv.TEST_REGISTERED_INSTALL, "/tmp/app");

  const winEnv = quickUninstallEnv("C:\\Temp\\fixture", {}, {
    baseEnv: { Temp: "C:\\Windows\\Temp", LocalAppData: "C:\\Temp\\shared\\LocalAppData" },
    platform: "win32",
  });
  assert.equal("Temp" in winEnv, false);
  assert.equal("LocalAppData" in winEnv, false);
  assert.equal(winEnv.TEMP, "C:\\Temp\\fixture\\tmp");
  assert.equal(winEnv.LOCALAPPDATA, "C:\\Temp\\fixture\\LocalAppData");
});

test("formatPwshFailure surfaces exit code, signal, stdout, and stderr when pwsh fails", () => {
  const segvMessage = formatPwshFailure({
    error: Object.assign(new Error("Command failed"), { code: null, signal: "SIGSEGV" }),
    code: null,
    signal: "SIGSEGV",
    stdout: "",
    stderr: "",
  });
  assert.match(segvMessage, /code=null, signal=SIGSEGV/);
  assert.match(segvMessage, /stdout: <empty>/);
  assert.match(segvMessage, /stderr: <empty>/);

  const exitMessage = formatPwshFailure({
    error: Object.assign(new Error("Command failed"), { code: 1, signal: null }),
    code: 1,
    signal: null,
    stdout: "Quick-uninstalling WGSExtract\n",
    stderr: "Refusing to run quick uninstall\n",
  });
  assert.match(exitMessage, /code=1, signal=null/);
  assert.match(exitMessage, /stdout: Quick-uninstalling WGSExtract/);
  assert.match(exitMessage, /stderr: Refusing to run quick uninstall/);
});

test("findExecutableOnPath excludes Windows batch shims for directExec and resolves empty POSIX PATH entries", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-path-lookup-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const shimDir = path.join(root, "shim");
  const binDir = path.join(root, "bin");
  await mkdir(shimDir, { recursive: true });
  await mkdir(binDir, { recursive: true });
  await writeFile(path.join(shimDir, "pwsh.cmd"), "@echo off\r\n");
  await writeFile(path.join(binDir, "pwsh.exe"), "");

  const winEnv = { PATH: `${shimDir};${binDir}`, PATHEXT: ".CMD;.BAT;.EXE;.COM" };
  assert.equal(
    findExecutableOnPath("pwsh", { env: winEnv, platform: "win32", directExec: true }),
    path.resolve(binDir, "pwsh.exe"),
  );
  assert.equal(
    findExecutableOnPath("pwsh.cmd", { env: winEnv, platform: "win32", directExec: true }),
    null,
  );
  assert.equal(
    findExecutableOnPath("pwsh", { env: winEnv, platform: "win32", directExec: false }),
    path.resolve(shimDir, "pwsh.cmd"),
  );

  if (process.platform !== "win32") {
    const cwdTool = path.join(root, "local-tool");
    await writeFile(cwdTool, "#!/bin/sh\n");
    await chmod(cwdTool, 0o644);
    assert.equal(
      findExecutableOnPath("local-tool", { env: { PATH: `:${binDir}` }, cwd: root, platform: "linux" }),
      null,
      "non-executable file in empty POSIX PATH entry must not match",
    );
    await chmod(cwdTool, 0o755);
    const resolved = findExecutableOnPath("local-tool", { env: { PATH: `:${binDir}` }, cwd: root, platform: "linux" });
    assert.equal(resolved, path.resolve(root, "local-tool"));
    assert.equal(path.isAbsolute(resolved), true);
    assert.equal(
      findExecutableOnPath("local-tool", { env: { PATH: "" }, cwd: root, platform: "linux" }),
      path.resolve(root, "local-tool"),
      "explicitly empty POSIX PATH searches cwd",
    );
    assert.equal(
      findExecutableOnPath("local-tool", { env: {}, cwd: root, platform: "linux" }),
      null,
      "unset PATH does not search cwd",
    );
  }
});
