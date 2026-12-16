import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { mkdtemp, readFile, rm, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import * as wgsextractdBin from "../scripts/wgsextractd-bin.mjs";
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
if (args[0] === "version") {
  process.stdout.write("go version go1.27.5 linux/amd64\\n");
  process.exit(0);
}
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

test("#2766: ensureWgsextractd rebuilds when dest binary is replaced with an older binary between calls", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-replaced-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const sourceFile = path.join(sourceDir, "main.go");
  mkdirSync(sourceDir, { recursive: true });
  mkdirSync(distDir, { recursive: true });
  await writeFile(sourceFile, "package main\n", "utf8");

  try {
    let buildCalls = 0;
    const buildImpl = (outputPath) => {
      buildCalls += 1;
      writeFileSync(outputPath, `fresh-build-${buildCalls}`, "utf8");
      return outputPath;
    };

    const first = await withGuardedPath(tempRoot, () => ensureWgsextractd({ destPath, sourceDir, buildImpl }));
    const second = await withGuardedPath(tempRoot, () => ensureWgsextractd({ destPath, sourceDir, buildImpl }));
    assert.equal(first, destPath);
    assert.equal(second, destPath);
    assert.equal(buildCalls, 1);

    // Replace dest with an older binary whose mtime precedes sourceFile.
    await writeFile(destPath, "stale-old-binary", "utf8");
    const olderTime = new Date(statSync(sourceFile).mtimeMs - 60_000);
    await utimes(destPath, olderTime, olderTime);

    const third = await withGuardedPath(tempRoot, () => ensureWgsextractd({ destPath, sourceDir, buildImpl }));
    assert.equal(third, destPath);
    assert.equal(buildCalls, 2, "replacing dest with an older binary must invalidate memoization and rebuild");
    assert.equal(await readFile(destPath, "utf8"), "fresh-build-2");
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: ensureWgsextractd never steals a live, corrupt, or reserved-PID lock on timeout", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-no-steal-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const lockPath = `${destPath}.lock`;
  mkdirSync(sourceDir, { recursive: true });
  mkdirSync(distDir, { recursive: true });
  await writeFile(path.join(sourceDir, "main.go"), "package main\n", "utf8");

  const cases = [
    {
      label: "live owner with old createdAt",
      content: JSON.stringify({ pid: process.pid, createdAt: Date.now() - 600_000, token: "live-owner" }),
      expectedMessage: new RegExp(`held by pid ${process.pid}`),
    },
    {
      label: "corrupt JSON lock",
      content: "{not-valid-json",
      expectedMessage: /unreadable or corrupt/,
    },
    {
      label: "reserved pid 0",
      content: JSON.stringify({ pid: 0, createdAt: Date.now() - 600_000, token: "pid-zero" }),
      expectedMessage: /invalid\/reserved pid 0/,
    },
    {
      label: "reserved pid 1",
      content: JSON.stringify({ pid: 1, createdAt: Date.now() - 600_000, token: "pid-one" }),
      expectedMessage: /invalid\/reserved pid 1/,
    },
    {
      label: "negative pid -1",
      content: JSON.stringify({ pid: -1, createdAt: Date.now() - 600_000, token: "pid-neg" }),
      expectedMessage: /invalid\/reserved pid -1/,
    },
  ];

  try {
    for (const testCase of cases) {
      await writeFile(lockPath, testCase.content, "utf8");
      const oldTime = new Date(Date.now() - 600_000);
      await utimes(lockPath, oldTime, oldTime);

      let buildCalls = 0;
      await withGuardedPath(tempRoot, () => {
        assert.throws(
          () => ensureWgsextractd({
            destPath,
            sourceDir,
            lockTimeoutMs: 40,
            lockPollMs: 10,
            buildImpl: (outputPath) => {
              buildCalls += 1;
              writeFileSync(outputPath, "should-not-build", "utf8");
              return outputPath;
            },
          }),
          (error) => {
            assert.match(error.message, /Timed out waiting for wgsextractd build lock/, testCase.label);
            assert.match(error.message, testCase.expectedMessage, testCase.label);
            return true;
          },
          testCase.label,
        );
      });
      assert.equal(buildCalls, 0, `${testCase.label}: must not build while lock is held`);
      assert.equal(existsSync(lockPath), true, `${testCase.label}: must never unlink lock on timeout`);
      assert.equal(await readFile(lockPath, "utf8"), testCase.content, `${testCase.label}: lock content must stay intact`);
    }
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: two waiters racing on the same dead stale lock reclaim atomically without stealing successor lock", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-two-waiters-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const lockPath = `${destPath}.lock`;
  const buildLogPath = path.join(tempRoot, "builds.log");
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
    JSON.stringify({ pid: deadPid, createdAt: Date.now() - 10_000, token: "shared-dead-owner" }),
    "utf8",
  );

  try {
    const childEnv = { ...process.env };
    if (process.platform !== "win32") {
      const binDir = path.join(tempRoot, "guard-bin");
      mkdirSync(binDir, { recursive: true });
      await createFakeGoShim(binDir, { allowedRoot: tempRoot });
      childEnv.PATH = `${binDir}${path.delimiter}${process.env.PATH ?? ""}`;
    }

    const childScript = `
import { appendFileSync, readFileSync, writeFileSync } from "node:fs";
import { buildWgsextractd, ensureWgsextractd } from ${JSON.stringify(wgsextractdBinUrl)};

const lockPath = ${JSON.stringify(lockPath)};
const sleepBuf = new Int32Array(new SharedArrayBuffer(4));
const built = ensureWgsextractd({
  destPath: ${JSON.stringify(destPath)},
  sourceDir: ${JSON.stringify(sourceDir)},
  lockPollMs: 10,
  buildImpl: (outputPath) => buildWgsextractd(outputPath, {
    spawnSyncImpl: (_cmd, args) => {
      const beforeLock = JSON.parse(readFileSync(lockPath, "utf8"));
      if (beforeLock.pid !== process.pid) {
        throw new Error("lock before sleep owned by " + beforeLock.pid + ", expected " + process.pid);
      }
      Atomics.wait(sleepBuf, 0, 0, 250);
      const afterLock = JSON.parse(readFileSync(lockPath, "utf8"));
      if (afterLock.pid !== process.pid || afterLock.token !== beforeLock.token) {
        throw new Error("successor lock was modified or stolen during build");
      }
      const target = args[args.indexOf("-o") + 1];
      appendFileSync(${JSON.stringify(buildLogPath)}, String(process.pid) + "\\n", "utf8");
      writeFileSync(target, "atomically-reclaimed-binary", "utf8");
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

    assert.equal(first.code, 0, `first waiter failed (code=${first.code}): ${first.stderr}`);
    assert.equal(second.code, 0, `second waiter failed (code=${second.code}): ${second.stderr}`);
    assert.equal(first.stdout, destPath);
    assert.equal(second.stdout, destPath);
    assert.equal(await readFile(destPath, "utf8"), "atomically-reclaimed-binary");

    const buildLines = (await readFile(buildLogPath, "utf8")).trim().split("\n").filter(Boolean);
    assert.equal(buildLines.length, 1, `expected exactly one build after stale lock reclaim, got ${buildLines.length}`);
    assert.deepEqual(readdirSync(distDir), [path.basename(destPath)], "no lock or reclaim files should remain");
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: isConfirmedDeadPid enforces safe PID bounds and treats only ESRCH as confirmed dead", () => {
  assert.equal(typeof wgsextractdBin.isConfirmedDeadPid, "function");
  let killCalls = 0;
  const spyKill = () => {
    killCalls += 1;
  };

  for (const invalidPid of [0, -1, -100, 1, 1.5, Number.NaN, Number.POSITIVE_INFINITY, 0x80000000, null, undefined, "123"]) {
    assert.equal(
      wgsextractdBin.isConfirmedDeadPid(invalidPid, { killImpl: spyKill }),
      false,
      `invalid/reserved pid ${String(invalidPid)} must never be confirmed dead`,
    );
  }
  assert.equal(killCalls, 0, "must never call process.kill on invalid or reserved PIDs");

  assert.equal(
    wgsextractdBin.isConfirmedDeadPid(4242, { killImpl: () => {} }),
    false,
    "live process must not be confirmed dead",
  );
  assert.equal(
    wgsextractdBin.isConfirmedDeadPid(4242, {
      killImpl: () => { throw Object.assign(new Error("EPERM"), { code: "EPERM" }); },
    }),
    false,
    "EPERM must be treated conservatively as alive/indeterminate",
  );
  assert.equal(
    wgsextractdBin.isConfirmedDeadPid(4242, {
      killImpl: () => { throw Object.assign(new Error("EINVAL"), { code: "EINVAL" }); },
    }),
    false,
    "unknown error codes must not be treated as confirmed dead",
  );
  assert.equal(
    wgsextractdBin.isConfirmedDeadPid(4242, {
      killImpl: () => { throw Object.assign(new Error("ESRCH"), { code: "ESRCH" }); },
    }),
    true,
    "ESRCH on valid PID must be confirmed dead",
  );
});

test("#2766: releaseOwnedLock retries transient errors, ignores only ENOENT, and surfaces release failures", async () => {
  assert.equal(typeof wgsextractdBin.releaseOwnedLock, "function");
  assert.equal(typeof wgsextractdBin.withBuildLock, "function");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-release-"));
  const lockPath = path.join(tempRoot, "wgsextractd.lock");

  try {
    // 1. Retries transient EBUSY and succeeds once unlink clears.
    const token = "owner-token-1";
    await writeFile(lockPath, JSON.stringify({ pid: process.pid, createdAt: Date.now(), token }), "utf8");
    let unlinkAttempts = 0;
    wgsextractdBin.releaseOwnedLock(lockPath, token, {
      maxAttempts: 5,
      retryDelayMs: 1,
      unlinkSyncImpl: (target) => {
        unlinkAttempts += 1;
        if (unlinkAttempts < 3) {
          throw Object.assign(new Error("busy"), { code: "EBUSY" });
        }
        assert.equal(target, lockPath);
      },
    });
    assert.equal(unlinkAttempts, 3);

    // 2. Does not unlink when lock is owned by another token.
    let foreignUnlinks = 0;
    wgsextractdBin.releaseOwnedLock(lockPath, "different-token", {
      maxAttempts: 3,
      retryDelayMs: 1,
      unlinkSyncImpl: () => { foreignUnlinks += 1; },
    });
    assert.equal(foreignUnlinks, 0);

    // 3. Ignores ENOENT cleanly.
    wgsextractdBin.releaseOwnedLock(path.join(tempRoot, "absent.lock"), token, {
      maxAttempts: 3,
      retryDelayMs: 1,
    });

    // 4. Surfaces error when retries are exhausted on an owned lock.
    let exhaustedAttempts = 0;
    assert.throws(
      () => wgsextractdBin.releaseOwnedLock(lockPath, token, {
        maxAttempts: 3,
        retryDelayMs: 1,
        unlinkSyncImpl: () => {
          exhaustedAttempts += 1;
          throw Object.assign(new Error("still locked"), { code: "EPERM" });
        },
      }),
      /Failed to release wgsextractd build lock/,
    );
    assert.equal(exhaustedAttempts, 3);

    // 5. Rejects invalid maxAttempts values with RangeError.
    for (const badMaxAttempts of [
      Number.NaN,
      Number.POSITIVE_INFINITY,
      Number.NEGATIVE_INFINITY,
      0,
      -1,
      1.5,
      "2",
      null,
    ]) {
      assert.throws(
        () => wgsextractdBin.releaseOwnedLock(lockPath, token, { maxAttempts: badMaxAttempts }),
        RangeError,
        `invalid maxAttempts ${String(badMaxAttempts)} must throw RangeError`,
      );
    }

    // 6. Preserves corrupt/non-object lock files on release and throws a clear error.
    for (const corruptContent of ["{not-valid-json", "null", "123", "[]", "{}"]) {
      await writeFile(lockPath, corruptContent, "utf8");
      let corruptUnlinkCalls = 0;
      assert.throws(
        () => wgsextractdBin.releaseOwnedLock(lockPath, token, {
          maxAttempts: 2,
          retryDelayMs: 1,
          unlinkSyncImpl: () => { corruptUnlinkCalls += 1; },
        }),
        /Failed to release wgsextractd build lock.*unreadable or corrupt/,
        `corrupt lock content ${corruptContent} must throw corrupt error`,
      );
      assert.equal(corruptUnlinkCalls, 0, `must never unlink corrupt lock (${corruptContent})`);
      assert.equal(existsSync(lockPath), true, `corrupt lock file must be preserved (${corruptContent})`);
      assert.equal(await readFile(lockPath, "utf8"), corruptContent);
    }

    // 7. withBuildLock surfaces release error when body succeeds, and preserves body error (including frozen errors) when body fails.
    const lockedPath = path.join(tempRoot, "body-ok.lock");
    assert.throws(
      () => wgsextractdBin.withBuildLock(lockedPath, () => "ok", {
        releaseOptions: {
          maxAttempts: 2,
          retryDelayMs: 1,
          unlinkSyncImpl: () => { throw Object.assign(new Error("denied"), { code: "EACCES" }); },
        },
      }),
      /Failed to release wgsextractd build lock/,
    );
    await rm(lockedPath, { force: true });

    const bodyError = new Error("go build exploded");
    assert.throws(
      () => wgsextractdBin.withBuildLock(lockedPath, () => { throw bodyError; }, {
        releaseOptions: {
          maxAttempts: 2,
          retryDelayMs: 1,
          unlinkSyncImpl: () => { throw Object.assign(new Error("denied"), { code: "EACCES" }); },
        },
      }),
      (error) => {
        assert.equal(error, bodyError, "body failure must not be masked by lock release error");
        assert.match(error.lockReleaseError?.message ?? "", /Failed to release wgsextractd build lock/);
        return true;
      },
    );
    await rm(lockedPath, { force: true });

    const frozenBodyError = Object.freeze(new Error("frozen build failed"));
    assert.throws(
      () => wgsextractdBin.withBuildLock(lockedPath, () => { throw frozenBodyError; }, {
        releaseOptions: {
          maxAttempts: 2,
          retryDelayMs: 1,
          unlinkSyncImpl: () => { throw Object.assign(new Error("denied"), { code: "EACCES" }); },
        },
      }),
      (error) => {
        assert.equal(error, frozenBodyError, "frozen body error must not be masked by TypeError");
        assert.equal(Object.isFrozen(error), true);
        return true;
      },
    );
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: waiters never unlink an existing .reclaim lock and fail closed on timeout", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-reclaim-orphan-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const lockPath = `${destPath}.lock`;
  const reclaimLockPath = `${lockPath}.reclaim`;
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

  const oldTime = new Date(Date.now() - 600_000);
  const orphanReclaimContent = JSON.stringify({
    pid: deadPid,
    createdAt: oldTime.getTime(),
    token: "dead-reclaim-owner",
  });

  const cases = [
    {
      label: "dead main lock with orphaned dead-PID .reclaim lock",
      mainContent: JSON.stringify({ pid: deadPid, createdAt: oldTime.getTime(), token: "dead-main-owner" }),
      expectedMessage: /reclaim lock .* is present/,
    },
    {
      label: "live main lock with orphaned dead-PID .reclaim lock",
      mainContent: JSON.stringify({ pid: process.pid, createdAt: oldTime.getTime(), token: "live-main-owner" }),
      expectedMessage: new RegExp(`held by pid ${process.pid}`),
    },
  ];

  try {
    for (const testCase of cases) {
      await writeFile(lockPath, testCase.mainContent, "utf8");
      await writeFile(reclaimLockPath, orphanReclaimContent, "utf8");
      await utimes(lockPath, oldTime, oldTime);
      await utimes(reclaimLockPath, oldTime, oldTime);

      let buildCalls = 0;
      await withGuardedPath(tempRoot, () => {
        assert.throws(
          () => ensureWgsextractd({
            destPath,
            sourceDir,
            lockTimeoutMs: 40,
            lockPollMs: 10,
            buildImpl: (outputPath) => {
              buildCalls += 1;
              writeFileSync(outputPath, "should-not-build", "utf8");
              return outputPath;
            },
          }),
          (error) => {
            assert.match(error.message, /Timed out waiting for wgsextractd build lock/, testCase.label);
            assert.match(error.message, testCase.expectedMessage, testCase.label);
            return true;
          },
          testCase.label,
        );
      });

      assert.equal(buildCalls, 0, `${testCase.label}: must not build while .reclaim blocks reclaim`);
      assert.equal(existsSync(reclaimLockPath), true, `${testCase.label}: must NEVER unlink .reclaim`);
      assert.equal(await readFile(reclaimLockPath, "utf8"), orphanReclaimContent, `${testCase.label}: .reclaim must stay intact`);
      assert.equal(existsSync(lockPath), true, `${testCase.label}: main lock must stay intact`);
      assert.equal(await readFile(lockPath, "utf8"), testCase.mainContent, `${testCase.label}: main lock content must stay intact`);
    }
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("#2766: ensureWgsextractd validates lock durations and caps wait sleep to remaining deadline", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextractd-validate-"));
  const sourceDir = path.join(tempRoot, "daemon-src");
  const distDir = path.join(tempRoot, "dist");
  const destPath = path.join(distDir, daemonBinaryName());
  const lockPath = `${destPath}.lock`;
  mkdirSync(sourceDir, { recursive: true });
  mkdirSync(distDir, { recursive: true });
  await writeFile(path.join(sourceDir, "main.go"), "package main\n", "utf8");

  try {
    for (const badTimeout of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, 0, -1, "100"]) {
      assert.throws(
        () => ensureWgsextractd({ destPath, sourceDir, lockTimeoutMs: badTimeout }),
        RangeError,
        `invalid lockTimeoutMs ${String(badTimeout)} must throw RangeError`,
      );
    }
    for (const badPoll of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, 0, -5, "50"]) {
      assert.throws(
        () => ensureWgsextractd({ destPath, sourceDir, lockPollMs: badPoll }),
        RangeError,
        `invalid lockPollMs ${String(badPoll)} must throw RangeError`,
      );
    }

    await writeFile(
      lockPath,
      JSON.stringify({ pid: process.pid, createdAt: Date.now(), token: "live-cap-test" }),
      "utf8",
    );
    const startedAt = Date.now();
    await withGuardedPath(tempRoot, () => {
      assert.throws(
        () => ensureWgsextractd({
          destPath,
          sourceDir,
          lockTimeoutMs: 60,
          lockPollMs: 60_000,
          buildImpl: (outputPath) => outputPath,
        }),
        /Timed out waiting for wgsextractd build lock/,
      );
    });
    const elapsedMs = Date.now() - startedAt;
    assert.ok(elapsedMs < 2_000, `large lockPollMs must be capped to deadline (took ${elapsedMs}ms)`);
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
