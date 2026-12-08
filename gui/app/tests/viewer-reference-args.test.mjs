import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { copyFile, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { viewerReferenceArgs } from "../dist/web/src/server/viewer-session.js";

const powershell = process.platform === "win32" ? "powershell.exe" : "pwsh";
const powershellAvailable = !spawnSync(powershell, ["-NoProfile", "-Command", "exit 0"]).error;
const approved = ["C:\\Users\\me\\refs\\hg38.fa.fai", "C:\\Users\\me\\refs\\-odd, name.fa"];

test("#2368: viewer-reference gets each approved Windows path as its own argument", () => {
    assert.deepEqual(viewerReferenceArgs("C:\\in\\sample.bam", "C:\\cfg\\config.toml", true, approved), [
        "C:\\in\\sample.bam", "C:\\cfg\\config.toml", "--mito-origin",
        "--approved-online-only", approved[0], "--approved-online-only", approved[1],
    ]);
});

test("#2368: approved drive paths reach Python intact through the Windows viewer-reference wrapper", { skip: !powershellAvailable }, async (t) => {
    const root = await mkdtemp(path.join(tmpdir(), "viewer-reference-args-"));
    t.after(() => rm(root, { force: true, recursive: true }));
    const windows = path.join(root, "scripts", "windows");
    await mkdir(windows, { recursive: true });
    await copyFile(path.resolve("../examples/WGSExtract/scripts/windows/viewer-reference.ps1"), path.join(windows, "viewer-reference.ps1"));
    // Stands in for run-wgsextract-env.ps1, forwarding the arguments the same way, and prints
    // what viewer_reference.py would receive instead of starting the CLI's runtime.
    const printArgs = path.join(root, "print-args.mjs");
    await writeFile(printArgs, "process.stdout.write(JSON.stringify(process.argv.slice(2)));\n");
    await writeFile(path.join(windows, "run-wgsextract-env.ps1"),
        "& $env:VIEWER_TEST_NODE $env:VIEWER_TEST_PRINT_ARGS @($args | Select-Object -Skip 2)\nexit $LASTEXITCODE\n");
    const args = viewerReferenceArgs("C:\\in\\sample.bam", "C:\\cfg\\config.toml", false, approved);
    // platformCommand's PowerShell invocation for a viewer-reference.ps1 beside viewer-reference.sh.
    const run = spawnSync(powershell, ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path.join(windows, "viewer-reference.ps1"), ...args], {
        encoding: "utf8",
        env: { ...process.env, VIEWER_TEST_NODE: process.execPath, VIEWER_TEST_PRINT_ARGS: printArgs },
    });
    assert.equal(run.status, 0, run.stderr);
    assert.deepEqual(JSON.parse(run.stdout), args);
});
