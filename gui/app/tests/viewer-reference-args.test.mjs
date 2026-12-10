import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { viewerReferenceArgs } from "../dist/web/src/server/viewer-session.js";

const powershell = process.platform === "win32" ? "powershell.exe" : "pwsh";
const powershellAvailable = !spawnSync(powershell, ["-NoProfile", "-Command", "exit 0"]).error;
const windowsCommandLineLimit = 32_767;
const approvalsFile = "C:\\Users\\me\\AppData\\Local\\Temp\\wgsextract-gui-viewer-approvals-abc\\approvals.json";

function windowsCommandLineLength(executable, args) {
    // CreateProcessW joins executable + args with spaces and quotes arguments containing whitespace.
    const quote = (value) => (/\s/.test(value) ? `"${value}"` : value);
    return [executable, ...args].map(quote).join(" ").length;
}

function longWindowsApprovalPaths() {
    const dir = `C:\\Users\\researcher\\OneDrive - University Medical Center\\WGSExtract\\reference\\genomes\\${"nested-reference-archive\\".repeat(16)}`;
    const paths = [];
    for (let index = 0; index < 32; index += 1) {
        const stem = `hg38-reference-${String(index).padStart(2, "0")}-`;
        const padLength = Math.max(1, 533 - dir.length - stem.length - ".fa".length);
        const fasta = `${dir}${stem}${"x".repeat(padLength)}.fa`;
        paths.push(fasta, `${fasta}.fai`);
    }
    return paths;
}

test("#2368, #2404: viewer-reference passes the approvals file path as its own argument", () => {
    assert.deepEqual(viewerReferenceArgs("C:\\in\\sample.bam", "C:\\cfg\\config.toml", false), [
        "C:\\in\\sample.bam", "C:\\cfg\\config.toml",
    ]);
    assert.deepEqual(viewerReferenceArgs("C:\\in\\sample.bam", "C:\\cfg\\config.toml", true, approvalsFile), [
        "C:\\in\\sample.bam", "C:\\cfg\\config.toml", "--mito-origin",
        "--approved-online-only-file", approvalsFile,
    ]);
});

test("#2404: Windows command line for 32 long FASTAs plus indexes stays well below 32,767 characters", () => {
    const longApproved = longWindowsApprovalPaths();
    assert.equal(longApproved.length, 64);
    assert.ok(longApproved.every((file) => file.length >= 530 && file.length <= 545), `unexpected path length: ${longApproved[0].length}`);
    const script = "C:\\Users\\researcher\\AppData\\Local\\WGSExtract-gui\\BundleWorkspaces\\wgs-extract\\scripts\\windows\\viewer-reference.ps1";
    const wrapperPrefix = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script];

    // Passing these 64 paths directly in argv would exceed Windows's 32,767-character limit.
    const inlineArgs = [
        "C:\\in\\sample.bam", "C:\\cfg\\config.toml",
        ...longApproved.flatMap((file) => ["--approved-online-only", file]),
    ];
    assert.ok(
        windowsCommandLineLength("powershell.exe", [...wrapperPrefix, ...inlineArgs]) > windowsCommandLineLimit,
        "expected inline argv to exceed the Windows 32,767-char limit",
    );

    const fileArgs = viewerReferenceArgs("C:\\in\\sample.bam", "C:\\cfg\\config.toml", false, approvalsFile);
    const totalLength = windowsCommandLineLength("powershell.exe", [...wrapperPrefix, ...fileArgs]);
    assert.ok(totalLength < 2000 && totalLength < windowsCommandLineLimit, `expected short command line, got ${totalLength}`);
});

test("#2368, #2404: approvals file with 64 long Windows paths reaches Python intact through viewer-reference.ps1", { skip: !powershellAvailable }, async (t) => {
    const root = await mkdtemp(path.join(tmpdir(), "viewer-reference-args-"));
    t.after(() => rm(root, { force: true, recursive: true }));
    const windows = path.join(root, "scripts", "windows");
    await mkdir(windows, { recursive: true });
    await copyFile(path.resolve("../examples/WGSExtract/scripts/windows/viewer-reference.ps1"), path.join(windows, "viewer-reference.ps1"));
    const longApproved = longWindowsApprovalPaths();
    longApproved[0] = "C:\\Users\\me\\refs\\-odd, name.fa";
    const tempFile = path.join(root, "approvals.json");
    await writeFile(tempFile, JSON.stringify(longApproved), { encoding: "utf8", mode: 0o600 });
    // Stands in for run-wgsextract-env.ps1, forwarding the arguments the same way, and prints
    // both argv and the parsed approvals file that viewer_reference.py would receive.
    const printArgs = path.join(root, "print-args.mjs");
    await writeFile(
        printArgs,
        "import { readFileSync } from 'node:fs';\n"
        + "const args = process.argv.slice(2);\n"
        + "const flagIndex = args.indexOf('--approved-online-only-file');\n"
        + "const approvals = flagIndex >= 0 ? JSON.parse(readFileSync(args[flagIndex + 1], 'utf8')) : [];\n"
        + "process.stdout.write(JSON.stringify({ args, approvals }));\n",
    );
    await writeFile(path.join(windows, "run-wgsextract-env.ps1"),
        "& $env:VIEWER_TEST_NODE $env:VIEWER_TEST_PRINT_ARGS @($args | Select-Object -Skip 2)\nexit $LASTEXITCODE\n");
    const args = viewerReferenceArgs("C:\\in\\sample.bam", "C:\\cfg\\config.toml", false, tempFile);
    // platformCommand's PowerShell invocation for a viewer-reference.ps1 beside viewer-reference.sh.
    const run = spawnSync(powershell, ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path.join(windows, "viewer-reference.ps1"), ...args], {
        encoding: "utf8",
        env: { ...process.env, VIEWER_TEST_NODE: process.execPath, VIEWER_TEST_PRINT_ARGS: printArgs },
    });
    assert.equal(run.status, 0, run.stderr);
    const parsed = JSON.parse(run.stdout);
    assert.deepEqual(parsed.args, args);
    assert.deepEqual(parsed.approvals, longApproved);
    assert.deepEqual(JSON.parse(await readFile(tempFile, "utf8")), longApproved);
});
