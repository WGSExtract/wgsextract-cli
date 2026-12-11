import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { chmod, cp, mkdir, mkdtemp, readFile, realpath, readdir, rm, symlink, writeFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";
import test from "node:test";
import { exampleBundleCopy } from "./example-bundle.mjs";
import { currentSetupPlatform } from "../dist/shared/setup-platforms.js";
import { forgetSetupWithStaleTools, runInitialSetupIfNeeded, runSetup, runSetupStep, runUninstall } from "../dist/web/src/server/setup-runner.js";
import { createProcessManager } from "../dist/web/src/server/process-runner.js";

const setupPowerShell = process.platform === "win32" ? "powershell.exe" : "pwsh";
const setupPowerShellAvailable = !spawnSync(setupPowerShell, ["-NoProfile", "-Command", "exit 0"]).error;

async function installRuntimeMarker(appDir) {
  const metadata = path.join(appDir, ".pixi", "envs", "default", "conda-meta");
  await mkdir(metadata, { recursive: true });
  await writeFile(path.join(metadata, "pixi"), "{}");
  const bin = path.join(path.dirname(appDir), "bin");
  await mkdir(bin, { recursive: true });
  await writeFile(path.join(bin, "wgsextract.cmd"), "@echo off\r\n");
}

test("normalizes setup platform aliases", () => {
  assert.equal(currentSetupPlatform("darwin"), "macos");
  assert.equal(currentSetupPlatform("mac"), "macos");
  assert.equal(currentSetupPlatform("win"), "windows");
  assert.equal(currentSetupPlatform("win32"), "windows");
  assert.equal(currentSetupPlatform("linux"), "linux");
  assert.equal(currentSetupPlatform("haiku"), "posix");
});

test("setup steps run without a wall-clock timeout and stop on cancellation", async () => {
  const calls = [];
  const controller = new AbortController();
  const manifest = {
    setup: {
      steps: [
        { id: "install", kind: "pixiInstall", label: "Install" },
        { id: "check", kind: "pathTool", label: "Check", value: "node" },
      ],
    },
  };
  const runProcess = async (executable, args, options) => {
    calls.push({ executable, args, options });
    controller.abort();
    throw new Error("Process cancelled.");
  };

  await assert.rejects(runSetup(manifest, tmpdir(), runProcess, () => {}, {}, controller.signal), /Process cancelled/);

  assert.equal(calls.length, 1);
  assert.equal(calls[0].options.timeoutMs, undefined);
  assert.equal(calls[0].options.signal, controller.signal);
});

test("setup and uninstall share one lock per workspace", async () => {
  const workspace = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-setup-lock-"));
  let release;
  const blocked = new Promise((resolve) => {
    release = resolve;
  });
  const manifest = {
    setup: { steps: [{ id: "install", kind: "pixiInstall", label: "Install" }] },
    uninstall: { steps: [{ id: "remove", kind: "pathTool", label: "Remove", value: "node" }] },
  };
  const runProcess = async () => {
    await blocked;
    return { exitCode: 0, stdout: "", stderr: "" };
  };
  try {
    const first = runSetup(manifest, workspace, runProcess);
    await assert.rejects(runSetup(manifest, workspace, runProcess), /already running for this bundle workspace/);
    await assert.rejects(runUninstall(manifest, `${workspace}${path.sep}`, runProcess), /already running/);
    release();
    assert.equal((await first).status, "ok");
    assert.equal((await runUninstall(manifest, workspace, runProcess)).status, "ok");
  }
  finally {
    await rm(workspace, { force: true, recursive: true });
  }
});

test("runs only the requested setup step", async () => {
  const calls = [];
  const manifest = {
    setup: {
      steps: [
        { id: "pixi", kind: "pathTool", label: "Find Pixi", value: "pixi" },
          {
            id: "deps",
            kind: "pixiRun",
            label: "Check deps",
            value: "wgsextract",
            arguments: ["deps", "check"],
            workingDirectory: "runtime/wgsextract-cli/app",
          },
      ],
    },
  };
  const runProcess = async (executable, args, options) => {
    calls.push({ executable, args, options });
    return { exitCode: 0, stdout: "ok\n", stderr: "" };
  };
  const bundleRoot = path.resolve("bundle");

  const result = await runSetupStep(manifest, bundleRoot, runProcess, "deps");

  assert.equal(calls.length, 1);
  assert.equal(calls[0].executable, process.platform === "win32" ? "pixi" : "/usr/bin/env");
  assert.deepEqual(calls[0].args, process.platform === "win32"
    ? ["run", "wgsextract", "deps", "check"]
    : ["pixi", "run", "wgsextract", "deps", "check"]);
  assert.equal(calls[0].options.cwd, path.join(bundleRoot, "runtime", "wgsextract-cli", "app"));
  assert.equal(Object.hasOwn(calls[0].options, "elevatedEnv"), false);
  assert.equal(result.id, "deps");
  assert.equal(result.status, "ok");
  assert.equal(result.stdout, "ok\n");
  assert.equal(Number.isFinite(result.durationMs), true);
});

test("wraps admin setup steps with elevated execution", async (t) => {
  const calls = [];
  const previousParentEnv = process.env.WGSEXTRACT_GUI_TEST_PARENT_ENV;
  process.env.WGSEXTRACT_GUI_TEST_PARENT_ENV = "parent-value";
  t.after(() => {
    if (previousParentEnv == null) {
      delete process.env.WGSEXTRACT_GUI_TEST_PARENT_ENV;
    } else {
      process.env.WGSEXTRACT_GUI_TEST_PARENT_ENV = previousParentEnv;
    }
  });
  const manifest = {
    setup: {
      steps: [
        {
          id: "admin",
          kind: "setupScript",
          label: "Admin install",
          value: "scripts/admin.sh",
          requiresAdmin: true,
          environment: {
            SETUP_VALUE: "needs spaces",
            TOOL_HOME: "{{bundleRoot}}/runtime/tool",
          },
        },
      ],
    },
  };
  const bundleRoot = path.resolve("bundle");
  const runProcess = async (executable, args, options) => {
    calls.push({ executable, args, options });
    return { exitCode: 0, stdout: "ok\n", stderr: "" };
  };

  const result = await runSetupStep(manifest, bundleRoot, runProcess, "admin");

  assert.equal(result.status, "ok");
  assert.equal(calls.length, 1);
  if (process.platform === "win32") {
    assert.equal(result.command.startsWith("sudo "), false);
    assert.equal(calls[0].options.requiresAdmin, true);
    assert.equal(calls[0].options.elevatedEnv.WGSEXTRACT_GUI_TEST_PARENT_ENV, "parent-value");
    assert.equal(calls[0].options.elevatedEnv.SETUP_VALUE, "needs spaces");
    assert.equal(calls[0].options.elevatedEnv.TOOL_HOME, path.join(bundleRoot, "runtime", "tool"));
    assert.equal(calls[0].options.elevatedEnv.WGSEXTRACT_GUI_BUNDLE_ROOT, bundleRoot);
    assert.equal(calls[0].options.elevatedEnv.WGSEXTRACT_GUI_BUNDLE_WORKSPACE, bundleRoot);
  } else if (process.platform === "darwin") {
    assert.equal(result.command.startsWith("sudo "), true);
    assert.equal(calls[0].executable, "/usr/bin/osascript");
    assert.equal(calls[0].options.cwd, undefined);
    assert.match(calls[0].args[1], /with administrator privileges/);
    assert.match(calls[0].args[1], /'SETUP_VALUE=needs spaces'/);
    assert.match(calls[0].args[1], /WGSEXTRACT_GUI_BUNDLE_ROOT=/);
  } else {
    assert.equal(result.command.startsWith("sudo "), true);
    assert.equal(calls[0].executable, "/usr/bin/sudo");
    assert.equal(calls[0].args[0], "/usr/bin/env");
    assert.equal(calls[0].args.includes("SETUP_VALUE=needs spaces"), true);
    assert.equal(calls[0].args.includes(`TOOL_HOME=${path.join(bundleRoot, "runtime", "tool")}`), true);
    assert.equal(calls[0].args.some((argument) => argument.startsWith("WGSEXTRACT_GUI_BUNDLE_ROOT=")), true);
    assert.equal(calls[0].args.at(-1), path.join(bundleRoot, "scripts", "admin.sh"));
    assert.equal(calls[0].options.cwd, bundleRoot);
  }
});

test("skips setup steps for other platforms", async () => {
  const calls = [];
  const otherPlatform = process.platform === "darwin" ? "windows" : "macos";
  const manifest = {
    setup: {
      steps: [
        { id: "platform-only", kind: "pathTool", label: "Other Platform", value: "other-tool", platforms: [otherPlatform] },
        { id: "portable", kind: "pathTool", label: "Portable", value: "portable-tool" },
      ],
    },
  };
  const runProcess = async (executable, args, options) => {
    calls.push({ executable, args, options });
    return { exitCode: 0, stdout: "ok\n", stderr: "" };
  };

  const result = await runSetup(manifest, path.resolve("bundle"), runProcess);

  assert.equal(result.status, "ok");
  assert.deepEqual(result.results.map((step) => step.id), ["portable"]);
  assert.equal(calls.length, 1);
  assert.ok(calls[0].args.includes("portable-tool"));
});

test("uses Windows equivalents for setup commands", async (t) => {
  if (process.platform !== "win32") {
    t.skip("Windows command resolution is platform-specific.");
    return;
  }
  const calls = [];
  const manifest = {
    setup: {
      steps: [
        { id: "pixi", kind: "pathTool", label: "Pixi", value: "pixi" },
        { id: "script", kind: "setupScript", label: "Script", value: "scripts/setup-wgsextract-pixi.sh" },
      ],
    },
  };
  const bundleRoot = path.resolve("..", "examples", "WGSExtract");
  const runProcess = async (executable, args, options) => {
    calls.push({ executable, args, options });
    return { exitCode: 0, stdout: "", stderr: "" };
  };

  await runSetupStep(manifest, bundleRoot, runProcess, "pixi");
  await runSetupStep(manifest, bundleRoot, runProcess, "script");

  assert.equal(calls[0].executable, "where.exe");
  assert.deepEqual(calls[0].args, ["pixi"]);
  assert.equal(calls[1].executable, "powershell.exe");
  assert.deepEqual(calls[1].args.slice(0, 5), ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]);
  assert.equal(calls[1].args[5], path.join(bundleRoot, "scripts", "windows", "setup-wgsextract-pixi.ps1"));
});

test("WGSExtract platform script folders have complete script sets", async () => {
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const bundleRoot = path.join(repoRoot, "examples", "WGSExtract");
  const manifest = (await import("../dist/web/src/server/bundle-loader.js")).loadManifestFromRoot;
  await manifest(bundleRoot);
});

test("WGSExtract keeps platform scripts out of the shared script root", async () => {
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const scriptsRoot = path.join(repoRoot, "examples", "WGSExtract", "scripts");
  const scriptExtensions = new Set([".sh", ".ps1", ".py"]);
  const rootScripts = (await readdir(scriptsRoot, { withFileTypes: true }))
    .filter((entry) => entry.isFile() && scriptExtensions.has(path.extname(entry.name)))
    .map((entry) => path.basename(entry.name, path.extname(entry.name)));
  const platformScripts = new Set();

  for (const directoryName of ["posix", "windows"]) {
    const directory = path.join(scriptsRoot, directoryName);
    for (const entry of await readdir(directory, { withFileTypes: true })) {
      if (entry.isFile() && scriptExtensions.has(path.extname(entry.name))) {
        platformScripts.add(path.basename(entry.name, path.extname(entry.name)));
      }
    }
  }

  assert.deepEqual(rootScripts.filter((script) => platformScripts.has(script)).sort(), []);
});

test("WGSExtract Windows config bootstrap keeps the user's folders in the users workspace, run logs in the bundle workspace", async (t) => {
  if (process.platform !== "win32") {
    t.skip("Windows config bootstrap behavior is platform-specific.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const script = path.join(repoRoot, "examples", "WGSExtract", "scripts", "windows", "bootstrap-wgsextract-config.ps1");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-config-"));
  const bundle = path.join(tempRoot, "bundle");
  const users = path.join(tempRoot, "users");
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });
  const bootstrap = async (extra = {}) => {
    const env = { ...process.env, WGSEXTRACT_GUI_BUNDLE_WORKSPACE: bundle, WGSEXTRACT_GUI_USERS_WORKSPACE: users, ...extra };
    delete env.WGSEXTRACT_GUI_CONFIG_PATH;
    const result = await processManager.runProcess("powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script], { env });
    assert.equal(result.exitCode, 0, result.stderr);
    return JSON.parse(result.stdout);
  };
  const setting = (key, folder) => new RegExp(`^${key} = "${escapeRegExp(tomlBasicStringValue(folder))}"$`, "m");

  try {
    const fresh = await bootstrap();
    assert.equal(fresh.path, path.join(users, "config.toml"));
    // Unset: outputs go to a wgse folder beside each command's input files.
    assert.match(fresh.contents, /^output_directory = ""$/m);
    for (const [key, folder] of [["mygenomes_library", "mygenomes"], ["reference_library", "reference"], ["reference_genome_library", "genomes"], ["temp_directory", "temp"]]) {
      assert.match(fresh.contents, setting(key, path.join(users, folder)));
    }
    assert.match(fresh.contents, setting("log_dir", path.join(bundle, "logs")));
    assert.doesNotMatch(fresh.contents, /^(dataset_library|genome_library)/m);

    // A separately installed CLI (a server's) keeps its system folders where it does by default.
    const separate = await bootstrap({ WGSEXTRACT_GUI_CLI_INSTALL: "separate" });
    assert.match(separate.contents, setting("mygenomes_library", path.join(users, "mygenomes")));
    assert.doesNotMatch(separate.contents, /^(reference_library|reference_genome_library|temp_directory)/m);

    // Existing saved input paths remain valid during the workspace split.
    await mkdir(path.join(users, "datasets", "joe"), { recursive: true });
    await writeFile(path.join(users, "config.toml"), `dataset_library = "${tomlBasicStringValue(path.join(users, "datasets"))}"
`);
    const upgraded = await bootstrap();
    assert.match(upgraded.contents, setting("mygenomes_library", path.join(users, "datasets")));
    assert.ok(existsSync(path.join(users, "datasets", "joe")));

    // An older workspace whose genomes holds the user's own genomes: reference genomes still go
    // beside the reference data, never inside it, where they would be sized as reference data.
    await mkdir(path.join(users, "genomes", "joe"), { recursive: true });
    await writeFile(path.join(users, "config.toml"), `mygenomes_library = "${tomlBasicStringValue(path.join(users, "genomes"))}"
`);
    const collided = await bootstrap();
    assert.match(collided.contents, setting("mygenomes_library", path.join(users, "genomes")));
    assert.match(collided.contents, setting("reference_genome_library", path.join(users, "reference-genomes")));
  } finally {
    await processManager.terminateAllProcesses();
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("WGSExtract Windows repair actions forward to CLI file mode", async (t) => {
  if (process.platform !== "win32") {
    t.skip("Windows PowerShell wrapper behavior is platform-specific.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const scriptsRoot = path.join(repoRoot, "examples", "WGSExtract", "scripts", "windows");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-repair-"));
  const appDir = path.join(tempRoot, "runtime", "app");
  const outDir = path.join(tempRoot, "out");
  const fakePixi = path.join(tempRoot, "pixi.ps1");
  const vcfInput = path.join(tempRoot, "sample.vcf");
  const bamInput = path.join(tempRoot, "sample.bam");
  const configPath = path.join(tempRoot, "settings", "config.toml");
  const previousPixi = process.env.PIXI;
  const previousAppDir = process.env.WGSEXTRACT_APP_DIR;
  const previousConfigPath = process.env.WGSEXTRACT_GUI_CONFIG_PATH;
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    await installRuntimeMarker(appDir);
    await mkdir(outDir, { recursive: true });
    await writeFile(vcfInput, "original-vcf\n");
    await writeFile(bamInput, "original-bam\n");
    await writeFile(fakePixi, [
      "param([Parameter(Position=0, ValueFromRemainingArguments=$true)][string[]]$Rest, [Parameter(ValueFromPipeline=$true)]$PipelineInput)",
      "begin { $stdinLines = @() }",
      "process { if ($null -ne $PipelineInput) { $stdinLines += [string]$PipelineInput } }",
      "end {",
      "  $log = Join-Path $PSScriptRoot 'calls.log'",
      "  Add-Content -LiteralPath $log -Value ('PIXI|' + ($Rest -join '|') + '|STDIN=' + ($stdinLines -join '\\n'))",
      "  if ($Rest.Count -ge 5 -and $Rest[0] -eq 'run' -and $Rest[1] -eq 'wgsextract' -and $Rest[2] -eq '--config' -and ($Rest[4] -eq 'repair' -or $Rest[4] -eq 'reads')) {",
      "    foreach ($line in $stdinLines) { Write-Output ('REPAIRED:' + $line) }",
      "    exit 0",
      "  }",
      "  Write-Output ('fake pixi ' + ($Rest -join ' '))",
      "  exit 0",
      "}",
      "",
    ].join("\r\n"));
    process.env.PIXI = fakePixi;
    process.env.WGSEXTRACT_APP_DIR = appDir;
    process.env.WGSEXTRACT_GUI_CONFIG_PATH = configPath;

    const vcfResult = await processManager.runProcess("powershell.exe", [
      "-NoProfile",
      "-ExecutionPolicy",
      "Bypass",
      "-File",
      path.join(scriptsRoot, "run-wgsextract.ps1"),
      "vcf",
      "repair",
      "--source",
      "ftdna",
      "--input",
      vcfInput,
      "--outdir",
      outDir,
    ], { env: process.env });
    assert.equal(vcfResult.exitCode, 0, vcfResult.stderr);

    const bamResult = await processManager.runProcess("powershell.exe", [
      "-NoProfile",
      "-ExecutionPolicy",
      "Bypass",
      "-File",
      path.join(scriptsRoot, "run-wgsextract.ps1"),
      "reads",
      "repair",
      "--input",
      bamInput,
      "--outdir",
      outDir,
    ], { env: process.env });
    assert.equal(bamResult.exitCode, 0, bamResult.stderr);

    const calls = await readFile(path.join(tempRoot, "calls.log"), "utf8");
    assert.match(calls, new RegExp(`PIXI\\|run\\|--no-install\\|--frozen\\|wgsextract\\|--config\\|${escapeRegExp(configPath)}\\|vcf\\|repair\\|--source\\|ftdna\\|--input\\|${escapeRegExp(vcfInput)}\\|--outdir\\|${escapeRegExp(outDir)}\\|STDIN=`));
    assert.match(calls, new RegExp(`PIXI\\|run\\|--no-install\\|--frozen\\|wgsextract\\|--config\\|${escapeRegExp(configPath)}\\|reads\\|repair\\|--input\\|${escapeRegExp(bamInput)}\\|--outdir\\|${escapeRegExp(outDir)}\\|STDIN=`));
  } finally {
    await processManager.terminateAllProcesses();
    setOrDeleteEnv("PIXI", previousPixi);
    setOrDeleteEnv("WGSEXTRACT_APP_DIR", previousAppDir);
    setOrDeleteEnv("WGSEXTRACT_GUI_CONFIG_PATH", previousConfigPath);
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("WGSExtract Windows runtime wrapper does not wait for stdin unless requested", async (t) => {
  if (process.platform !== "win32") {
    t.skip("Windows PowerShell wrapper behavior is platform-specific.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const sourceScripts = path.join(repoRoot, "examples", "WGSExtract", "scripts", "windows");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-no-stdin-"));
  const scriptsRoot = path.join(tempRoot, "scripts");
  const appDir = path.join(tempRoot, "app");
  const fakePixi = path.join(tempRoot, "pixi.cmd");
  const previousPixi = process.env.PIXI;
  const previousAppDir = process.env.WGSEXTRACT_APP_DIR;
  const previousForwardStdin = process.env.WGSEXTRACT_FORWARD_STDIN;
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    await cp(sourceScripts, scriptsRoot, { recursive: true });
    await installRuntimeMarker(appDir);
    await writeFile(fakePixi, [
      "@echo off",
      `>> "${path.join(tempRoot, "calls.log")}" echo PIXI^|%*`,
      "exit /b 0",
      "",
    ].join("\r\n"));
    process.env.PIXI = fakePixi;
    process.env.WGSEXTRACT_APP_DIR = appDir;
    delete process.env.WGSEXTRACT_FORWARD_STDIN;

    const result = await processManager.runProcess(path.join(scriptsRoot, "run-wgsextract-env.ps1"), [
      "wgsextract",
      "ref",
      "list",
    ], { env: process.env, timeoutMs: 5_000 });

    assert.equal(result.exitCode, 0, result.stderr);
    const calls = await readFile(path.join(tempRoot, "calls.log"), "utf8");
    assert.match(calls, /PIXI\|run --no-install --frozen wgsextract ref list/);
  } finally {
    await processManager.terminateAllProcesses();
    setOrDeleteEnv("PIXI", previousPixi);
    setOrDeleteEnv("WGSEXTRACT_APP_DIR", previousAppDir);
    setOrDeleteEnv("WGSEXTRACT_FORWARD_STDIN", previousForwardStdin);
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("WGSExtract Windows runtime wrapper rejects BAM and CRAM index inputs", async (t) => {
  if (process.platform !== "win32") {
    t.skip("Windows PowerShell wrapper behavior is platform-specific.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const scriptsRoot = path.join(repoRoot, "examples", "WGSExtract", "scripts", "windows");
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    const result = await processManager.runProcess("powershell.exe", [
      "-NoProfile",
      "-ExecutionPolicy",
      "Bypass",
      "-File",
      path.join(scriptsRoot, "run-wgsextract.ps1"),
      "microarray",
      "--input",
      "sample.cram.crai",
    ], { env: process.env });

    assert.equal(result.exitCode, 2);
    assert.match(result.stderr, /Selected CRAM index file/);
    assert.match(result.stderr, /Choose the CRAM data file instead: sample\.cram(\s|$)/);
  } finally {
    await processManager.terminateAllProcesses();
  }
});

test("WGSExtract POSIX runtime wrapper rejects BAM and CRAM index inputs", async (t) => {
  if (process.platform === "win32") {
    t.skip("POSIX shell wrapper behavior is covered on non-Windows platforms.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const script = path.join(repoRoot, "examples", "WGSExtract", "scripts", "posix", "run-wgsextract.sh");
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    const cramResult = await processManager.runProcess("sh", [
      script,
      "microarray",
      "--input",
      "sample.CRAM.CRAI",
    ], { env: process.env });
    assert.equal(cramResult.exitCode, 2);
    assert.match(cramResult.stderr, /Selected CRAM index file/);
    assert.match(cramResult.stderr, /Choose the CRAM data file instead: sample\.CRAM(\s|$)/);

    const bamResult = await processManager.runProcess("sh", [
      script,
      "microarray",
      "--input=sample.BAM.BAI",
    ], { env: process.env });
    assert.equal(bamResult.exitCode, 2);
    assert.match(bamResult.stderr, /Selected BAM index file/);
    assert.match(bamResult.stderr, /Choose the BAM data file instead: sample\.BAM(\s|$)/);

    const missingRefPath = path.join(
      await mkdtemp(path.join(tmpdir(), "missing-wgsextract-reference-")),
      "reference.fa",
    );
    const refResult = await processManager.runProcess("sh", [
      script,
      "microarray",
      "--input=sample.bam",
      "--ref",
      missingRefPath,
    ], { env: process.env });
    assert.equal(refResult.exitCode, 2);
    assert.match(refResult.stderr, /Reference genome was not found/);
    assert.match(refResult.stderr, /Library page or rerun setup/);

    const directoryRefPath = await mkdtemp(path.join(tmpdir(), "wgsextract-reference-library-"));
    const directoryRefResult = await processManager.runProcess("sh", [
      script,
      "microarray",
      "--input=sample.bam",
      "--ref",
      directoryRefPath,
    ], { env: process.env });
    assert.equal(directoryRefResult.exitCode, 2);
    assert.match(directoryRefResult.stderr, /must be a FASTA file/);
    assert.match(directoryRefResult.stderr, /Reference genome dropdown/);
  } finally {
    await processManager.terminateAllProcesses();
  }
});

test("runs WGSExtract POSIX setup scripts from nested script folders", async (t) => {
  if (process.platform === "win32") {
    t.skip("This regression covers POSIX packaged setup script paths.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const sourceBundleRoot = path.join(repoRoot, "examples", "WGSExtract");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-posix-setup-"));
  const bundleRoot = path.join(tempRoot, "WGSExtract");
  // The CLI setup installed, wherever the app's data folder is on this platform.
  const appDir = path.join(tempRoot, "runtime", "wgsextract-cli", "app");
  const fakePixi = path.join(tempRoot, "pixi");
  const previousPixi = process.env.PIXI;
  const previousAppDir = process.env.WGSEXTRACT_APP_DIR;
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    await cp(sourceBundleRoot, bundleRoot, { recursive: true });
    await rm(path.join(bundleRoot, "reference"), { force: true, recursive: true });
    await installRuntimeMarker(appDir);
    await writeFile(fakePixi, "#!/bin/sh\necho fake pixi \"$@\"\nexit 0\n");
    await chmod(fakePixi, 0o755);
    process.env.PIXI = fakePixi;
    process.env.WGSEXTRACT_APP_DIR = appDir;

    const { loadManifestFromRoot } = await import("../dist/web/src/server/bundle-loader.js");
    const manifest = await loadManifestFromRoot(bundleRoot);
    const result = await runSetupStep(
      manifest,
      bundleRoot,
      processManager.runProcess,
      "bootstrap-reference-library",
    );

    assert.equal(result.status, "ok", [result.stdout, result.stderr].filter(Boolean).join("\n"));
    assert.match(result.command, /scripts\/posix\/bootstrap-reference-library\.sh/);
    assert.match(result.stdout, /fake pixi run --no-install --frozen python .*bootstrap_reference_library\.py/);
  } finally {
    await processManager.terminateAllProcesses();
    setOrDeleteEnv("PIXI", previousPixi);
    setOrDeleteEnv("WGSEXTRACT_APP_DIR", previousAppDir);
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("runs WGSExtract platform setup scripts from nested script folders", async (t) => {
  if (process.platform !== "win32") {
    t.skip("This regression covers the packaged Windows setup script path.");
    return;
  }

  // The bootstrap script writes the bundle's config.toml, so it runs in a copy.
  const bundleRoot = await exampleBundleCopy(t);
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-setup-"));
  const appDir = path.join(tempRoot, "runtime", "wgsextract-cli", "app");
  const referenceLibrary = path.join(tempRoot, "reference");
  const fakePixi = path.join(tempRoot, "pixi.cmd");
  const previousPixi = process.env.PIXI;
  const previousAppDir = process.env.WGSEXTRACT_APP_DIR;
  const previousReferenceLibrary = process.env.WGSEXTRACT_REFERENCE_LIBRARY;
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    await installRuntimeMarker(appDir);
    await writeFile(fakePixi, [
      "@echo off",
      "echo fake pixi %*",
      "exit /b 0",
      "",
    ].join("\r\n"));
    await chmod(fakePixi, 0o755);
    process.env.PIXI = fakePixi;
    process.env.WGSEXTRACT_APP_DIR = appDir;
    process.env.WGSEXTRACT_REFERENCE_LIBRARY = referenceLibrary;

    const { loadManifestFromRoot } = await import("../dist/web/src/server/bundle-loader.js");
    const manifest = await loadManifestFromRoot(bundleRoot);
    const result = await runSetupStep(
      manifest,
      bundleRoot,
      processManager.runProcess,
      "bootstrap-reference-library",
    );

    assert.equal(result.status, "ok", [result.stdout, result.stderr].filter(Boolean).join("\n"));
    assert.match(result.command, /scripts\\windows\\bootstrap-reference-library\.ps1/);
    assert.match(result.stdout, /fake pixi run --no-install --frozen python .*bootstrap_reference_library\.py/);
  } finally {
    await processManager.terminateAllProcesses();
    setOrDeleteEnv("PIXI", previousPixi);
    setOrDeleteEnv("WGSEXTRACT_APP_DIR", previousAppDir);
    setOrDeleteEnv("WGSEXTRACT_REFERENCE_LIBRARY", previousReferenceLibrary);
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("WGSExtract Windows bootstrap runs ref bootstrap", async (t) => {
  if (process.platform !== "win32") {
    t.skip("Windows PowerShell setup behavior is platform-specific.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const sourceScript = path.join(repoRoot, "examples", "WGSExtract", "scripts", "windows", "bootstrap-reference-library.ps1");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-bootstrap-default-"));
  const scriptRoot = path.join(tempRoot, "scripts", "windows");
  const script = path.join(scriptRoot, "bootstrap-reference-library.ps1");
  const referenceLibrary = path.join(tempRoot, "reference");
  const previousReferenceLibrary = process.env.WGSEXTRACT_REFERENCE_LIBRARY;
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    await mkdir(scriptRoot, { recursive: true });
    await cp(sourceScript, script);
    await writeFile(path.join(scriptRoot, "run-wgsextract-env.ps1"), [
      "Write-Output \"fake wgsextract $($args -join ' ')\"",
      "exit 0",
      "",
    ].join("\r\n"));
    await mkdir(referenceLibrary, { recursive: true });
    process.env.WGSEXTRACT_REFERENCE_LIBRARY = referenceLibrary;

    const result = await processManager.runProcess("powershell.exe", [
      "-NoProfile",
      "-NonInteractive",
      "-ExecutionPolicy",
      "Bypass",
      "-File",
      script,
    ], { env: process.env });

    assert.equal(result.exitCode, 0, result.stderr);
    assert.match(result.stdout, /fake wgsextract python .*bootstrap_reference_library\.py/);
  } finally {
    await processManager.terminateAllProcesses();
    setOrDeleteEnv("WGSEXTRACT_REFERENCE_LIBRARY", previousReferenceLibrary);
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("runs WGSExtract uninstall steps and removes bundle runtime", async (t) => {
  if (process.platform !== "win32") {
    t.skip("This regression covers the packaged Windows uninstall script path.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const sourceBundleRoot = path.join(repoRoot, "examples", "WGSExtract");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-uninstall-"));
  const bundleRoot = path.join(tempRoot, "WGSExtract");
  const runtimeRoot = path.join(bundleRoot, "runtime", "wgsextract-cli");
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    await copyBundleWithoutRuntime(sourceBundleRoot, bundleRoot);
    await mkdir(path.join(runtimeRoot, "app"), { recursive: true });

    const { loadManifestFromRoot } = await import("../dist/web/src/server/bundle-loader.js");
    const manifest = await loadManifestFromRoot(bundleRoot);
    // Regression: this test ran the uninstall against the real app data folder, killing the user's running
    // job and deleting their CLI runtime. The runtime it removes must be the isolated one.
    await withIsolatedAppData(tempRoot, async (appData) => {
      const appDataRuntime = path.join(appData, "runtime", "wgsextract-cli");
      await mkdir(path.join(appDataRuntime, "app"), { recursive: true });

      const result = await runUninstall(manifest, bundleRoot, processManager.runProcess);

      assert.equal(result.status, "ok");
      assert.equal(result.results[0].id, "cleanup-wgsextract-runtime");
      await assert.rejects(() => mkdir(path.join(appDataRuntime, "sentinel")), /ENOENT/);
    });
    await assert.rejects(() => mkdir(path.join(runtimeRoot, "sentinel")), /ENOENT/);
  } finally {
    await processManager.terminateAllProcesses();
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("uninstall reverses install-manifest items (owned directories)", async (t) => {
  if (process.platform !== "win32") {
    t.skip("install-manifest reversal currently covered on Windows only.");
    return;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const sourceBundleRoot = path.join(repoRoot, "examples", "WGSExtract");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-wgsextract-manifest-"));
  const bundleRoot = path.join(tempRoot, "WGSExtract");
  const runtimeRoot = path.join(bundleRoot, "runtime", "wgsextract-cli");
  const ownedDir = path.join(tempRoot, "fake-pixi-install");
  // Use a synthetic PATH entry that should not appear in any real user PATH.
  const phantomPathEntry = path.join(tempRoot, "no-such-bin-dir-for-pixi");
  // msys2Install pointing at a non-existent root must safely no-op (no MSYS2 to actually purge here).
  const phantomMsys2Root = path.join(tempRoot, "no-such-msys64-root");
  const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  try {
    await copyBundleWithoutRuntime(sourceBundleRoot, bundleRoot);
    await mkdir(path.join(runtimeRoot, "app"), { recursive: true });
    await mkdir(path.join(ownedDir, "bin"), { recursive: true });
    await writeFile(path.join(ownedDir, "bin", "fake.exe"), "");
    const manifestContents = {
      format: 1,
      createdAt: new Date().toISOString(),
      items: [
        { type: "directory", path: ownedDir, ownedBy: "install_windows.bat" },
        // PATH entry that is not present in the real User PATH: must no-op safely.
        { type: "userPathEntry", path: phantomPathEntry, ownedBy: "install_windows.bat" },
        // msys2Install at a non-existent root: must no-op safely (not error).
        { type: "msys2Install", root: phantomMsys2Root, ownedBy: "install_windows.bat" },
        // Unknown type: must be tolerated with a warning, not fail the run.
        { type: "futureType", path: "ignored", ownedBy: "future" },
      ],
    };
    await writeFile(path.join(runtimeRoot, "install-manifest.json"), JSON.stringify(manifestContents));

    const { loadManifestFromRoot } = await import("../dist/web/src/server/bundle-loader.js");
    const manifest = await loadManifestFromRoot(bundleRoot);
    const result = await withIsolatedAppData(tempRoot, () => runUninstall(manifest, bundleRoot, processManager.runProcess));

    assert.equal(result.status, "ok");
    assert.equal(result.results[0].id, "cleanup-wgsextract-runtime");
    await assert.rejects(() => mkdir(path.join(ownedDir, "sentinel")), /ENOENT/);
    await assert.rejects(() => mkdir(path.join(runtimeRoot, "sentinel")), /ENOENT/);
  } finally {
    await processManager.terminateAllProcesses();
    await rm(tempRoot, { force: true, recursive: true });
  }
});

test("Windows WGSExtract setup delegates to upstream install_windows.bat", async (t) => {
  // Source-level invariants: this test is platform-agnostic because it just reads scripts.
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
  const setupScript = path.join(repoRoot, "examples", "WGSExtract", "scripts", "windows", "setup-wgsextract-pixi.ps1");
  const uninstallScript = path.join(repoRoot, "examples", "WGSExtract", "scripts", "windows", "uninstall-wgsextract.ps1");

  const setupSource = await readFile(setupScript, "utf8");
  const uninstallSource = await readFile(uninstallScript, "utf8");

  // Setup must shell out to upstream's install_windows.bat (not run `pixi install` itself).
  assert.match(setupSource, /install_windows\.bat/);
  assert.doesNotMatch(setupSource, /(^|\s)& \$pixi install(\s|$)/m,
    "setup should delegate pixi install to install_windows.bat, not run it directly");

  // Setup must snapshot pre-state so the manifest knows whether to own MSYS2 / Pixi.
  assert.match(setupSource, /\$msys2PreInstalled\s*=\s*Test-MsysInstall/);
  assert.match(setupSource, /\$pixiPreInstalled\s*=/);

  // Setup must emit an msys2Install manifest item only when an MSYS2-based CLI
  // (0.6.x and older) newly installed MSYS2; newer CLIs take every tool from Pixi.
  assert.match(setupSource, /\$usesMsys2\s*=\s*Test-Path[\s\S]*?setup_pacman_runtime\.ps1/);
  assert.match(setupSource, /if \(\$usesMsys2 -and -not \$msys2PreInstalled\)[\s\S]*?type\s*=\s*"msys2Install"/);
  // Only those CLIs get MSYS2_ROOT and the user folder for it, and only their
  // install is checked for MSYS2 afterwards: native ones would fail that check.
  assert.match(setupSource, /if \(\$usesMsys2\) \{[\s\S]*?New-WGSExtractUserFolder[\s\S]*?\$env:MSYS2_ROOT = \$msys2Root[\s\S]*?\} else \{\s*\$msys2InUserFolder = \$false/);
  assert.equal(setupSource.match(/New-WGSExtractUserFolder/g)?.length, 1);
  assert.equal(setupSource.match(/\$env:MSYS2_ROOT\s*=/g)?.length, 1);
  assert.match(setupSource, /if \(\$usesMsys2 -and -not \(Test-MsysInstall -Root \$msys2Root\)\)/);
  assert.doesNotMatch(setupSource, /if \(-not \(Test-MsysInstall -Root \$msys2Root\)\)/);

  // Uninstall must dispatch on the msys2Install item type via a dedicated handler.
  assert.match(uninstallSource, /"msys2Install"\s*\{[\s\S]*?Invoke-Msys2Uninstall/);
  assert.match(uninstallSource, /Invoke-Msys2Uninstall[\s\S]*?uninstall\.exe[\s\S]*?purge[\s\S]*?--confirm-command[\s\S]*?--accept-messages/);

  // Safety check: refuse to remove if the root isn't a recognizable MSYS2 install.
  assert.match(uninstallSource, /Test-MsysRootSafeToRemove/);
});

/**
 * Copies a bundle for an uninstall test without its `runtime` folder: a developer's bundle can hold one whose
 * install manifest names their real install, which the uninstall would stop and delete.
 */
function copyBundleWithoutRuntime(source, destination) {
  const runtime = path.join(source, "runtime");
  return cp(source, destination, {
    recursive: true,
    filter: (entry) => entry !== runtime && !entry.startsWith(runtime + path.sep),
  });
}

/**
 * Runs `run` with the app's data folder (WGSEXTRACT_GUI_APP_DATA, from LOCALAPPDATA or XDG_DATA_HOME) inside
 * `root`, returning that folder. The uninstall script stops processes using, and deletes, the runtime in the
 * app's data folder: run against the real one, it killed a user's running job and deleted their CLI runtime.
 */
async function withIsolatedAppData(root, run) {
  const previous = { LOCALAPPDATA: process.env.LOCALAPPDATA, XDG_DATA_HOME: process.env.XDG_DATA_HOME, HOME: process.env.HOME };
  process.env.LOCALAPPDATA = path.join(root, "LocalAppData");
  process.env.XDG_DATA_HOME = path.join(root, "data");
  if (process.platform === "darwin") process.env.HOME = root;
  try {
    const { appSupportDirectory } = await import("../dist/web/src/server/paths.js");
    return await run(appSupportDirectory());
  } finally {
    for (const [key, value] of Object.entries(previous)) {
      setOrDeleteEnv(key, value);
    }
  }
}

function setOrDeleteEnv(key, value) {
  if (value === undefined) {
    delete process.env[key];
  } else {
    process.env[key] = value;
  }
}

function escapeRegExp(value) {
  return String(value).replace(/[\\^$.*+?()[\]{}|]/g, "\\$&");
}

function tomlBasicStringValue(value) {
  return String(value).replaceAll("\\", "\\\\").replaceAll('"', '\\"');
}

test("rejects unknown setup step ids", async () => {
  await assert.rejects(
    runSetupStep({ setup: { steps: [] } }, path.resolve("bundle"), async () => ({ exitCode: 0 }), "missing"),
    /Unknown setup step: missing/
  );
});

test("runs and persists initial setup when no prior setup run exists", async () => {
  const savedStates = [];
  const emittedEvents = [];
  const bundle = {
    manifest: {
      setup: {
        steps: [{ id: "pixi", kind: "pathTool", label: "Find Pixi", value: "pixi" }],
      },
    },
    bundleState: { setupRun: null },
  };
  const runProcess = async (_executable, _args, options) => {
    options.onStdout?.("pixi\n");
    return { exitCode: 0, stdout: "pixi\n", stderr: "" };
  };

  const setupRun = await runInitialSetupIfNeeded(
    bundle,
    path.resolve("bundle"),
    runProcess,
    async (state) => savedStates.push(state),
    (event) => emittedEvents.push(event),
    true,
    () => "2026-05-09T19:20:00.000Z",
  );

  assert.equal(setupRun.status, "ok");
  assert.equal(setupRun.completedAt, "2026-05-09T19:20:00.000Z");
  assert.equal(setupRun.results[0].id, "pixi");
  assert.equal(bundle.bundleState.setupRun, setupRun);
  assert.deepEqual(savedStates, [{ setupRun }]);
  assert.deepEqual(emittedEvents.map((event) => event.type), ["step-start", "output", "step-complete", "complete"]);
});

test("streams setup process output before step completion", async () => {
  const emittedEvents = [];
  const manifest = {
    setup: {
      steps: [{ id: "install", kind: "setupScript", label: "Install", value: "scripts/install.sh" }],
    },
  };
  const runProcess = async (_executable, _args, options) => {
    options.onStdout?.("downloading\n");
    options.onStderr?.("installing\n");
    return { exitCode: 0, stdout: "downloading\n", stderr: "installing\n" };
  };

  const setupRun = await runSetup(manifest, path.resolve("bundle"), runProcess, (event) => {
    emittedEvents.push(event);
  });

  assert.equal(setupRun.status, "ok");
  assert.deepEqual(emittedEvents.map((event) => event.type), [
    "step-start",
    "output",
    "output",
    "step-complete",
    "complete",
  ]);
  assert.equal(emittedEvents[1].text, "downloading\n");
  assert.equal(emittedEvents[2].text, "installing\n");
});

test("setup fails before running steps when initial install size exceeds free space", async () => {
  const emittedEvents = [];
  let setupStepRunCount = 0;
  const manifest = {
    setup: {
      initialInstallSizeGB: 1_000_000_000,
      steps: [{ id: "install", kind: "setupScript", label: "Install", value: "scripts/install.sh" }],
    },
  };
  const runProcess = async (executable) => {
    if (String(executable).endsWith("install.sh")) {
      setupStepRunCount += 1;
    }
    return { exitCode: 0, stdout: "", stderr: "" };
  };

  const setupRun = await runSetup(manifest, path.resolve("bundle"), runProcess, (event) => {
    emittedEvents.push(event);
  });

  assert.equal(setupStepRunCount, 0);
  assert.equal(setupRun.status, "failed");
  assert.match(setupRun.error, /Need .* GB free/);
  assert.deepEqual(emittedEvents.map((event) => event.type), ["complete"]);
  assert.equal(emittedEvents[0].result.preflight.severity, "warning");
});

test("streams setup process output before failed step completion", async () => {
  const emittedEvents = [];
  const manifest = {
    setup: {
      steps: [{ id: "install", kind: "setupScript", label: "Install", value: "scripts/install.sh" }],
    },
  };
  const runProcess = async (_executable, _args, options) => {
    options.onStdout?.("downloaded\n");
    options.onStderr?.("failed install\n");
    return { exitCode: 7, stdout: "downloaded\n", stderr: "failed install\n" };
  };

  const setupRun = await runSetup(manifest, path.resolve("bundle"), runProcess, (event) => {
    emittedEvents.push(event);
  });

  assert.equal(setupRun.status, "failed");
  assert.deepEqual(emittedEvents.map((event) => event.type), [
    "step-start",
    "output",
    "output",
    "step-complete",
    "complete",
  ]);
  assert.equal(emittedEvents[1].text, "downloaded\n");
  assert.equal(emittedEvents[2].text, "failed install\n");
  assert.equal(emittedEvents[3].result.status, "failed");
});

test("skips initial setup when disabled, already run, or no steps exist", async () => {
  let runCount = 0;
  const runProcess = async () => {
    runCount += 1;
    return { exitCode: 0 };
  };
  const saveState = async () => {
    throw new Error("setup should not be persisted");
  };

  assert.equal(
    await runInitialSetupIfNeeded({ manifest: { setup: { steps: [{ id: "a" }] } }, bundleState: {} }, path.resolve("bundle"), runProcess, saveState, undefined, false),
    null,
  );
  assert.equal(
    await runInitialSetupIfNeeded({ manifest: { setup: { steps: [{ id: "a" }] } }, bundleState: { setupRun: { status: "ok" } } }, path.resolve("bundle"), runProcess, saveState),
    null,
  );
  assert.equal(
    await runInitialSetupIfNeeded({ manifest: { setup: { steps: [] } }, bundleState: {} }, path.resolve("bundle"), runProcess, saveState),
    null,
  );
  assert.equal(runCount, 0);
});

test("persists a failed initial setup when launching a setup command throws", async () => {
  const savedStates = [];
  const bundle = {
    manifest: {
      setup: {
        steps: [{ id: "missing", kind: "pathTool", label: "Missing Tool", value: "missing-tool" }],
      },
    },
    bundleState: {},
  };

  const setupRun = await runInitialSetupIfNeeded(
    bundle,
    path.resolve("bundle"),
    async () => {
      throw new Error("spawn failed");
    },
    async (state) => savedStates.push(state),
    undefined,
    true,
    () => "2026-05-09T19:21:00.000Z",
  );

  assert.equal(setupRun.status, "failed");
  assert.equal(setupRun.error, "spawn failed");
  assert.equal(setupRun.completedAt, "2026-05-09T19:21:00.000Z");
  assert.deepEqual(setupRun.results, []);
  assert.deepEqual(savedStates, [{ setupRun }]);
});

test("a finished setup whose installed tools are gone is forgotten, so the app offers setup again", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-setup-tools-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const tool = path.join(root, "app data", "runtime", "tool", "bin", "tool");
  const manifest = { setup: { steps: [{ id: "tool", kind: "pathTool", value: tool }] } };
  const state = path.join(root, "state.json");

  await writeFile(state, JSON.stringify({ setupRun: { status: "ok", results: [] } }));
  await mkdir(path.dirname(tool), { recursive: true });
  await writeFile(tool, "");
  assert.equal(await forgetSetupWithStaleTools(manifest, root), false);
  assert.deepEqual(JSON.parse(await readFile(state, "utf8")).setupRun, { status: "ok", results: [] });

  await rm(tool);
  assert.equal(await forgetSetupWithStaleTools(manifest, root), true);
  assert.equal(JSON.parse(await readFile(state, "utf8")).setupRun, null);
  // Nothing to forget once setup hasn't run.
  assert.equal(await forgetSetupWithStaleTools(manifest, root), false);
  // #1992: missing tools after a failed attempt must not hide that failure on restart.
  const failed = { status: "failed", error: "Tool install stopped", results: [] };
  await writeFile(state, JSON.stringify({ setupRun: failed }));
  assert.equal(await forgetSetupWithStaleTools(manifest, root), false);
  assert.deepEqual(JSON.parse(await readFile(state, "utf8")).setupRun, failed);
});

test("#1686 upgrading the CLI after a completed 0.8.10 Setup", async (t) => {
  const bundle = await exampleBundleCopy(t);
  const state = path.join(bundle, "state.json");
  const pin = path.join(bundle, "scripts", "wgsextract-release-tag.txt");
  const { loadManifestFromRoot } = await import("../dist/web/src/server/bundle-loader.js");
  await withIsolatedAppData(path.dirname(bundle), async (appData) => {
    const app = path.join(appData, "runtime", "wgsextract-cli", "app");
    const bin = path.join(path.dirname(app), "bin");
    await mkdir(app, { recursive: true });
    await mkdir(bin, { recursive: true });
    await writeFile(path.join(app, "pixi.toml"), '[workspace]\nversion = "0.8.10"\n');
    await writeFile(path.join(bin, process.platform === "win32" ? "wgsextract.cmd" : "wgsextract"), "");
    await writeFile(state, JSON.stringify({ setupRun: { status: "ok", results: [] } }));

    await writeFile(pin, "v0.8.10\n");
    assert.equal(await forgetSetupWithStaleTools(await loadManifestFromRoot(bundle), bundle), false);
    await writeFile(pin, "v0.9.0\n");
    const upgraded = await loadManifestFromRoot(bundle);
    assert.equal(await forgetSetupWithStaleTools(upgraded, bundle), true);
    assert.equal(JSON.parse(await readFile(state, "utf8")).setupRun, null);

    await writeFile(path.join(app, ".wgsextract-release-tag"), "v0.9.0\n");
    await writeFile(state, JSON.stringify({ setupRun: { status: "ok", results: [] } }));
    assert.equal(await forgetSetupWithStaleTools(upgraded, bundle), false);
  });

  await t.test("Windows Setup launches the new CLI after upgrade and restores the old CLI on failure or cancellation", {
    skip: !setupPowerShellAvailable,
  }, async (t) => {
    for (const outcome of ["upgrade", "failure", "cancellation"]) {
      await t.test(outcome, async (t) => {
        // macOS may expose the temp dir through /var while PowerShell records its physical path.
        const root = await realpath(await mkdtemp(path.join(tmpdir(), "wgse-upgrade-")));
        t.after(() => rm(root, { force: true, recursive: true }));
        const runtime = path.join(root, "runtimé");
        const bin = path.join(runtime, "bin");
        const app = path.join(runtime, "app");
        const usersWorkspace = path.join(root, "users workspace");
        const config = path.join(usersWorkspace, "config.toml");
        const pixiBase = path.join(root, "pixí data");
        const envs = path.join(pixiBase, "envs");
        const prefix = path.join(envs, "fixture", "envs", "default");
        const archive = path.join(root, "archive.zip");
        const fixture = path.join(root, "source");
        const pixi = path.join(root, "pixi.ps1");
        const oldFile = path.join(app, "old-source-only");
        const tagMarker = path.join(app, ".wgsextract-release-tag");
        const scripts = path.join(path.dirname(fileURLToPath(import.meta.url)), "../../examples/WGSExtract/scripts/windows");
        for (const directory of [bin, path.join(app, ".pixi"), usersWorkspace, path.join(prefix, "conda-meta"), fixture]) {
          await mkdir(directory, { recursive: true });
        }
        await writeFile(path.join(app, "install_windows.bat"), "@echo off\r\nexit /b 99\r\n");
        await writeFile(path.join(app, "pixi.toml"), '[workspace]\nversion = "0.8.10"\n');
        await writeFile(path.join(app, ".pixi", "config.toml"), `detached-environments = '${envs}'\n`);
        await symlink(path.dirname(prefix), path.join(app, ".pixi", "envs"), "junction");
        await writeFile(path.join(bin, "wgsextract.cmd"), "@echo off\r\n");
        await writeFile(path.join(prefix, "conda-meta", "pixi"), JSON.stringify({ manifest_path: path.join(app, "pixi.toml") }));
        await writeFile(path.join(prefix, "version.txt"), "0.8.10");
        await writeFile(oldFile, "old source");
        await writeFile(path.join(runtime, "install-manifest.json"), JSON.stringify({ wgsextractRef: "v0.8.10", items: [] }));
        const settings = "# keep exactly as written\n";
        await writeFile(config, settings);

        await writeFile(path.join(fixture, "pixi.toml"), '[workspace]\nversion = "0.9.0"\n');
        await writeFile(path.join(fixture, "install_windows.bat"), "@echo off\r\npowershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%~dp0fixture.ps1\"\r\nexit /b %errorlevel%\r\n");
        await writeFile(path.join(fixture, "fixture.ps1"), `
  $ErrorActionPreference = 'Stop'
  $envs = $env:PIXI_PROJECT_ENVIRONMENT_DIR
  $prefix = Join-Path $envs 'fixture/envs/default'
  New-Item -ItemType Directory -Force -Path '.pixi', (Join-Path $prefix 'conda-meta') | Out-Null
  Set-Content -Encoding UTF8 '.pixi/config.toml' "detached-environments = '$envs'"
  @{manifest_path = (Join-Path $env:WGSEXTRACT_APP_DIR 'pixi.toml')} | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $prefix 'conda-meta/pixi')
  Set-Content (Join-Path $prefix 'version.txt') '0.9.0'
  ${outcome === "cancellation" ? "Write-Host 'replacement environment written'; Start-Sleep -Seconds 120" : ""}
  exit ${outcome === "failure" ? 23 : 0}
  `);
        await writeFile(pixi, `
  if ($args[0] -ne 'run' -or $args[-1] -ne '--version') { exit 1 }
  Get-Content (Join-Path $env:WGSEXTRACT_PIXI_BASE_DIR 'envs/fixture/envs/default/version.txt')
  exit 0
  `);
        const env = {
          ...process.env,
          LOCALAPPDATA: root,
          PIXI: pixi,
          WGSEXTRACT_APP_DIR: app,
          WGSEXTRACT_ARCHIVE_URL: archive,
          WGSEXTRACT_INSTALL_DIR: path.dirname(app),
          WGSEXTRACT_GUI_CONFIG_PATH: config,
          WGSEXTRACT_GUI_BUNDLE_WORKSPACE: usersWorkspace,
          WGSEXTRACT_MSYS2_ROOT: path.join(root, "no-msys2"),
          WGSEXTRACT_PIXI_BASE_DIR: pixiBase,
          WGSEXTRACT_REF: "v0.9.0",
        };
        if (process.platform !== "win32") {
          // The upstream batch installer is a boundary. This shim runs the same fixture on POSIX.
          env.ComSpec = path.join(root, "cmd");
          await writeFile(env.ComSpec, '#!/bin/sh\nexec pwsh -NoProfile -File ./fixture.ps1\n', { mode: 0o755 });
        }
        const manager = createProcessManager({ maxOutputBytes: 64_000, maxErrorBytes: 64_000 });
        t.after(() => manager.terminateAllProcesses());
        const run = (args, options = {}) => manager.runProcess(setupPowerShell,
          ["-NoProfile", "-ExecutionPolicy", "Bypass", ...args], { env, cwd: root, timeoutMs: 60_000, ...options });
        const versions = () => run(["-File", path.join(scripts, "run-wgsextract.ps1"), "--version"]);
        const before = await versions();
        assert.equal(before.stdout.trim(), "0.8.10", before.stderr);

        const zip = await run(["-Command", "Add-Type -AssemblyName System.IO.Compression.FileSystem; [IO.Compression.ZipFile]::CreateFromDirectory('source', $env:WGSEXTRACT_ARCHIVE_URL, 'Fastest', $true)"]);
        assert.equal(zip.exitCode, 0, zip.stderr);
        const setup = ["-File", path.join(scripts, "setup-wgsextract-pixi.ps1")];
        if (outcome === "cancellation") {
          const controller = new AbortController();
          await assert.rejects(run(setup, {
            signal: controller.signal,
            onStdout(text) {
              if (text.includes("replacement environment written")) controller.abort();
            },
          }), /cancelled/i);
        } else {
          const result = await run(setup);
          assert.equal(result.exitCode, outcome === "failure" ? 23 : 0, result.stderr);
        }
        const launched = await versions();
        const rolledBack = outcome !== "upgrade";
        assert.equal(launched.exitCode, 0, launched.stderr);
        assert.equal(launched.stdout.trim(), rolledBack ? "0.8.10" : "0.9.0");
        assert.equal(existsSync(oldFile), rolledBack);
        if (rolledBack) assert.equal(existsSync(tagMarker), false);
        else assert.equal((await readFile(tagMarker, "utf8")).trim(), "v0.9.0");
        const installed = JSON.parse((await readFile(path.join(runtime, "install-manifest.json"), "utf8")).trim());
        assert.equal(installed.wgsextractRef, rolledBack ? "v0.8.10" : "v0.9.0");
        assert.equal(await readFile(config, "utf8"), settings);
      });
    }
  });
});
