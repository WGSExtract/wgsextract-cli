import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { mkdtemp, readFile, rm, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { buildWgsextractd, daemonBinaryName, ensureWgsextractd } from "../scripts/wgsextractd-bin.mjs";
import { runTestBundle } from "./support/test-bundle-runner.mjs";

const wgsextractdBinUrl = pathToFileURL(
  path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../scripts/wgsextractd-bin.mjs"),
).href;

function runNodeScript(script, { env = process.env } = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["--input-type=module", "-e", script], {
      env,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("error", reject);
    child.on("close", (code, signal) => resolve({ code, signal, stdout, stderr }));
  });
}

async function createFakeGoShim(binDir, { allowedRoot, tracePath, payload = "built-binary" }) {
  const shimPath = path.join(binDir, "go");
  const script = `#!${process.execPath}
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";

const args = process.argv.slice(2);
const outIndex = args.indexOf("-o");
const target = outIndex >= 0 ? path.resolve(args[outIndex + 1]) : "";
const allowedRoot = path.resolve(${JSON.stringify(allowedRoot)});
if (!target || !target.startsWith(allowedRoot + path.sep)) {
  process.stderr.write("fake go refused target outside temp root: " + target + "\\n");
  process.exit(1);
}
const tracePath = ${JSON.stringify(tracePath ?? "")};
if (tracePath) {
  const outPath = process.env.TEST_EXPECTED_OUT_PATH || "";
  const outContentDuringBuild = outPath && existsSync(outPath) ? readFileSync(outPath, "utf8") : null;
  writeFileSync(tracePath, JSON.stringify({ target, outContentDuringBuild }), "utf8");
}
writeFileSync(target, ${JSON.stringify(payload)}, "utf8");
`;
  await writeFile(shimPath, script, "utf8");
  chmodSync(shimPath, 0o755);
  return shimPath;
}

async function withGuardedPath(tempRoot, fn) {
  if (process.platform === "win32") {
    return fn();
  }
  const binDir = path.join(tempRoot, "guard-bin");
  mkdirSync(binDir, { recursive: true });
  await createFakeGoShim(binDir, { allowedRoot: tempRoot });
  const previousPath = process.env.PATH ?? "";
  process.env.PATH = `${binDir}${path.delimiter}${previousPath}`;
  try {
    return await fn();
  } finally {
    process.env.PATH = previousPath;
  }
}

test("#2766: buildWgsextractd compiles to a temporary file and atomically replaces outputPath", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-atomic-"));
  const distDir = path.join(tempRoot, "dist");
  const outPath = path.join(distDir, daemonBinaryName());
  mkdirSync(distDir, { recursive: true });
  await writeFile(outPath, "previous-binary", "utf8");

  try {
    if (process.platform !== "win32") {
      const binDir = path.join(tempRoot, "bin");
      const tracePath = path.join(tempRoot, "go-trace.json");
      mkdirSync(binDir, { recursive: true });
      await createFakeGoShim(binDir, { allowedRoot: tempRoot, tracePath, payload: "new-binary" });
      const result = await runNodeScript(
        `import { buildWgsextractd } from ${JSON.stringify(wgsextractdBinUrl)};
         buildWgsextractd(${JSON.stringify(outPath)});`,
        {
          env: {
            ...process.env,
            PATH: `${binDir}${path.delimiter}${process.env.PATH ?? ""}`,
            TEST_EXPECTED_OUT_PATH: outPath,
          },
        },
      );
      assert.equal(result.code, 0, `child failed (code=${result.code}): ${result.stderr}`);
      const trace = JSON.parse(await readFile(tracePath, "utf8"));
      assert.notEqual(trace.target, outPath, "go build -o must target a temporary file, not outputPath directly");
      assert.equal(path.dirname(trace.target), distDir, "temp build file must live in outputPath's directory");
      assert.equal(trace.outContentDuringBuild, "previous-binary", "existing binary must stay intact while go build runs");
      assert.equal(await readFile(outPath, "utf8"), "new-binary");
      assert.equal(existsSync(trace.target), false, "temporary build file must not remain after rename");
      assert.notEqual(statSync(outPath).mode & 0o111, 0, "published POSIX binary must be executable");
    } else {
      let seenTarget = "";
      let outContentDuringBuild = "";
      buildWgsextractd(outPath, {
        spawnSyncImpl: (_cmd, args) => {
          seenTarget = args[args.indexOf("-o") + 1];
          outContentDuringBuild = readFileSync(outPath, "utf8");
          writeFileSync(seenTarget, "new-binary", "utf8");
          return { status: 0 };
        },
      });
      assert.notEqual(seenTarget, outPath, "go build -o must target a temporary file, not outputPath directly");
      assert.equal(path.dirname(seenTarget), distDir, "temp build file must live in outputPath's directory");
      assert.equal(outContentDuringBuild, "previous-binary", "existing binary must stay intact while go build runs");
      assert.equal(await readFile(outPath, "utf8"), "new-binary");
      assert.equal(existsSync(seenTarget), false, "temporary build file must not remain after rename");
    }
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: ensureWgsextractd serializes concurrent cross-process builds and builds only once", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-lock-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const buildLogPath = path.join(tempRoot, "builds.log");
  mkdirSync(sourceDir, { recursive: true });
  await writeFile(path.join(sourceDir, "main.go"), "package main\n", "utf8");

  try {
    const childEnv = { ...process.env };
    if (process.platform !== "win32") {
      const binDir = path.join(tempRoot, "guard-bin");
      mkdirSync(binDir, { recursive: true });
      await createFakeGoShim(binDir, { allowedRoot: tempRoot });
      childEnv.PATH = `${binDir}${path.delimiter}${process.env.PATH ?? ""}`;
    }

    const childScript = `
import { appendFileSync, writeFileSync } from "node:fs";
import { buildWgsextractd, ensureWgsextractd } from ${JSON.stringify(wgsextractdBinUrl)};

const sleepBuf = new Int32Array(new SharedArrayBuffer(4));
const built = ensureWgsextractd({
  destPath: ${JSON.stringify(destPath)},
  sourceDir: ${JSON.stringify(sourceDir)},
  lockPollMs: 20,
  buildImpl: (outputPath) => buildWgsextractd(outputPath, {
    spawnSyncImpl: (_cmd, args) => {
      const target = args[args.indexOf("-o") + 1];
      Atomics.wait(sleepBuf, 0, 0, 250);
      appendFileSync(${JSON.stringify(buildLogPath)}, String(process.pid) + "\\n", "utf8");
      writeFileSync(target, "complete-daemon-binary", "utf8");
      return { status: 0 };
    },
  }),
});
process.stdout.write(built);
`;

    const [first, second] = await Promise.all([
      runNodeScript(childScript, { env: childEnv }),
      runNodeScript(childScript, { env: childEnv }),
    ]);

    assert.equal(first.code, 0, `first worker failed (code=${first.code}): ${first.stderr}`);
    assert.equal(second.code, 0, `second worker failed (code=${second.code}): ${second.stderr}`);
    assert.equal(first.stdout, destPath);
    assert.equal(second.stdout, destPath);
    assert.equal(await readFile(destPath, "utf8"), "complete-daemon-binary");

    const buildLines = (await readFile(buildLogPath, "utf8")).trim().split("\n").filter(Boolean);
    assert.equal(buildLines.length, 1, `expected exactly one serialized build, got ${buildLines.length}`);
    assert.deepEqual(readdirSync(distDir), [path.basename(destPath)], "no lock or temp files should remain");
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: ensureWgsextractd recovers from a stale build lock held by a dead process", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-stale-lock-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const lockPath = `${destPath}.lock`;
  mkdirSync(sourceDir, { recursive: true });
  mkdirSync(distDir, { recursive: true });
  await writeFile(path.join(sourceDir, "main.go"), "package main\n", "utf8");

  const exitedChild = spawn(process.execPath, ["-e", "process.exit(0)"], {
    stdio: "ignore",
    windowsHide: true,
  });
  const deadPid = exitedChild.pid;
  await new Promise((resolve, reject) => {
    exitedChild.on("error", reject);
    exitedChild.on("close", resolve);
  });
  await writeFile(
    lockPath,
    JSON.stringify({ pid: deadPid, createdAt: Date.now() - 10_000, token: "dead-owner" }),
    "utf8",
  );

  try {
    let buildCalls = 0;
    const resolved = await withGuardedPath(tempRoot, () => ensureWgsextractd({
      destPath,
      sourceDir,
      lockPollMs: 10,
      buildImpl: (outputPath) => {
        buildCalls += 1;
        writeFileSync(outputPath, "recovered-binary", "utf8");
        return outputPath;
      },
    }));
    assert.equal(resolved, destPath);
    assert.equal(buildCalls, 1);
    assert.equal(await readFile(destPath, "utf8"), "recovered-binary");
    assert.equal(existsSync(lockPath), false, "lock file must be removed after recovery");
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: ensureWgsextractd memoizes within a process and rebuilds on source change or forceRebuild", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-memo-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const sourceFile = path.join(sourceDir, "main.go");
  mkdirSync(sourceDir, { recursive: true });
  mkdirSync(distDir, { recursive: true });
  await writeFile(sourceFile, "package main\n", "utf8");
  const futureTime = new Date(Date.now() + 60_000);
  await utimes(sourceFile, futureTime, futureTime);

  try {
    let buildCalls = 0;
    const buildImpl = (outputPath) => {
      buildCalls += 1;
      writeFileSync(outputPath, `build-${buildCalls}`, "utf8");
      return outputPath;
    };

    const first = await withGuardedPath(tempRoot, () => ensureWgsextractd({ destPath, sourceDir, buildImpl }));
    const second = await withGuardedPath(tempRoot, () => ensureWgsextractd({ destPath, sourceDir, buildImpl }));
    assert.equal(first, destPath);
    assert.equal(second, destPath);
    assert.equal(buildCalls, 1, "repeated in-process calls for unchanged sources must reuse memoized build");

    const laterTime = new Date(futureTime.getTime() + 5_000);
    await utimes(sourceFile, laterTime, laterTime);
    const third = await withGuardedPath(tempRoot, () => ensureWgsextractd({ destPath, sourceDir, buildImpl }));
    assert.equal(third, destPath);
    assert.equal(buildCalls, 2, "newer source mtime must trigger a rebuild");

    const fourth = await withGuardedPath(tempRoot, () => ensureWgsextractd({
      destPath,
      sourceDir,
      buildImpl,
      forceRebuild: true,
    }));
    assert.equal(fourth, destPath);
    assert.equal(buildCalls, 3, "forceRebuild must bypass memoization and rebuild");
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: runTestBundle surfaces daemon diagnostics when report.json is missing", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-report-diag-"));
  const reportPath = path.join(tempRoot, "report.json");
  const logPath = path.join(tempRoot, "test.log");

  try {
    await writeFile(logPath, "partial log output before crash\n", "utf8");
    const spawnError = Object.assign(new Error("spawn EBUSY"), {
      code: "EBUSY",
      stderr: "wgsextractd.exe is locked by another process",
      stdout: "starting daemon",
    });

    await assert.rejects(
      () => runTestBundle({
        daemonPath: "/fake/wgsextractd.exe",
        args: ["test-bundle"],
        reportPath,
        logPath,
        execFileImpl: async () => { throw spawnError; },
      }),
      (error) => {
        assert.match(error.message, /did not produce a valid report/);
        assert.match(error.message, /code: EBUSY/);
        assert.match(error.message, /error: spawn EBUSY/);
        assert.match(error.message, /wgsextractd\.exe is locked by another process/);
        assert.match(error.message, /starting daemon/);
        assert.match(error.message, /partial log output before crash/);
        return true;
      },
    );

    await writeFile(reportPath, JSON.stringify({ status: "passed", steps: [] }), "utf8");
    const ok = await runTestBundle({
      daemonPath: "/fake/wgsextractd.exe",
      args: ["test-bundle"],
      reportPath,
      logPath,
      execFileImpl: async () => ({ stdout: "ok", stderr: "" }),
    });
    assert.equal(ok.status, 0);
    assert.equal(ok.report.status, "passed");
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});
