import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { exploreSchedules } from "../../app/tests/support/schedule.mjs";
import {
  cacheSeedPath,
  cloneSeedToRunDir,
  hasSeedArtifacts,
  isSeedReady,
  preparePreviewCache,
  publishStagingSeed,
  SEED_READY_FILE,
} from "./vite-cache.mjs";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));

function waitForExit(child) {
  return child.exitCode !== null || child.signalCode !== null
    ? Promise.resolve([child.exitCode, child.signalCode])
    : once(child, "exit");
}

function nextMessage(child) {
  return new Promise((resolve, reject) => {
    const onMessage = (message) => {
      child.off("exit", onExit);
      resolve(message);
    };
    const onExit = (code, signal) => {
      child.off("message", onMessage);
      reject(new Error(`Worker exited unexpectedly (code=${code}, signal=${signal})`));
    };
    child.once("message", onMessage);
    child.once("exit", onExit);
  });
}

function cleanupMatchingEntries(dir, prefix) {
  try {
    for (const name of readdirSync(dir)) {
      if (name.startsWith(prefix)) {
        rmSync(path.join(dir, name), { recursive: true, force: true });
      }
    }
  } catch {
    // Ignore cleanup errors.
  }
}

function writeMinimalSeedFiles(dir, metadata = { optimized: { svelte: { file: "svelte.js" } } }) {
  mkdirSync(path.join(dir, "deps"), { recursive: true });
  writeFileSync(path.join(dir, "deps", "_metadata.json"), JSON.stringify(metadata));
  writeFileSync(path.join(dir, "deps", "svelte.js"), "export default {};\n");
  writeFileSync(path.join(dir, "_svelte_metadata.json"), JSON.stringify({ compilerOptions: { hmr: true } }));
}

test(
  "dev.mjs --warm-cache warms the Vite cache without binding any TCP or WebSocket port (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const warmDir = path.join(nextRoot, "node_modules", `.vite-test-warm-noport-${process.pid}-${Date.now()}`);
    t.after(() => {
      rmSync(warmDir, { recursive: true, force: true });
    });
    const noBindGuard = `data:text/javascript,${encodeURIComponent(`
      import net from "node:net";
      import dgram from "node:dgram";
      net.Server.prototype.listen = function (...args) {
        throw new Error("Unexpected net.Server.listen during --warm-cache: " + JSON.stringify(args));
      };
      dgram.Socket.prototype.bind = function (...args) {
        throw new Error("Unexpected dgram.Socket.bind during --warm-cache: " + JSON.stringify(args));
      };
    `)}`;
    const child = spawn(
      process.execPath,
      ["--import", noBindGuard, "scripts/dev.mjs", "--warm-cache", "--cache-dir", warmDir],
      { cwd: nextRoot, stdio: ["ignore", "pipe", "pipe"] }
    );
    let logs = "";
    child.stdout.on("data", (chunk) => {
      logs += chunk;
    });
    child.stderr.on("data", (chunk) => {
      logs += chunk;
    });
    const exited = once(child, "exit");
    t.after(async () => {
      if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
      await exited;
    });
    const [code, signal] = await exited;
    assert.equal(signal, null, logs);
    assert.equal(code, 0, logs);
    assert.equal(hasSeedArtifacts(warmDir), true, `Expected warm cache artifacts in ${warmDir}`);
  }
);

test("cacheSeedPath reflects node_modules/.package-lock.json and patches/*.patch mtimes (#2156)", (t) => {
  const tempRoot = mkdtempSync(path.join(tmpdir(), "wgse-vite-stamp-"));
  t.after(() => rmSync(tempRoot, { recursive: true, force: true }));

  mkdirSync(path.join(tempRoot, "node_modules"), { recursive: true });
  writeFileSync(path.join(tempRoot, "package-lock.json"), '{"lockfileVersion":3}');
  writeFileSync(path.join(tempRoot, "vite.config.js"), "export default {};");
  writeFileSync(path.join(tempRoot, "svelte.config.js"), "export default {};");
  writeFileSync(path.join(tempRoot, "node_modules", ".package-lock.json"), '{"packages":{"a":{"version":"1.0.0"}}}');

  const initial = cacheSeedPath(tempRoot);

  // Changing node_modules/.package-lock.json without touching package-lock.json must change the seed key.
  writeFileSync(path.join(tempRoot, "node_modules", ".package-lock.json"), '{"packages":{"a":{"version":"1.0.1"}}}');
  const afterHiddenLock = cacheSeedPath(tempRoot);
  assert.notEqual(afterHiddenLock, initial);

  // Adding a patch and updating its mtime must each change the seed key, matching Vite's lockfileHash.
  const patchesDir = path.join(tempRoot, "patches");
  mkdirSync(patchesDir, { recursive: true });
  const patchFile = path.join(patchesDir, "svelte+5.patch");
  writeFileSync(patchFile, "diff --git a/x b/x\n");
  utimesSync(patchFile, new Date(1_700_000_000_000), new Date(1_700_000_000_000));
  const withPatch = cacheSeedPath(tempRoot);
  assert.notEqual(withPatch, afterHiddenLock);

  utimesSync(patchFile, new Date(1_700_000_060_000), new Date(1_700_000_060_000));
  const afterPatchTouch = cacheSeedPath(tempRoot);
  assert.notEqual(afterPatchTouch, withPatch);
});

test(
  "preparePreviewCache publishes a seed atomically, reuses it, and cleans up clones (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const nodeModules = path.join(nextRoot, "node_modules");
    const seedName = `.vite-test-unit-seed-${process.pid}-${Date.now()}`;
    const privateSeed = path.join(nodeModules, seedName);
    t.after(() => {
      cleanupMatchingEntries(nodeModules, seedName);
    });

    let warmCalls = 0;
    let arrived = 0;
    let releaseRace;
    const allArrived = new Promise((resolve) => {
      releaseRace = resolve;
    });
    const warmSeed = async (stagingDir) => {
      warmCalls += 1;
      writeMinimalSeedFiles(stagingDir);
      arrived += 1;
      if (arrived === 3) releaseRace();
      await allArrived;
    };

    const clones = await Promise.all([
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed, warmSeed }),
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed, warmSeed }),
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed, warmSeed }),
    ]);
    try {
      assert.equal(warmCalls, 3);
      assert.equal(isSeedReady(privateSeed), true);
      assert.equal(existsSync(path.join(privateSeed, SEED_READY_FILE)), true);
      const seedEntries = readdirSync(nodeModules).filter((name) => name.startsWith(seedName));
      assert.deepEqual(seedEntries, [seedName], "Loser staging directories must be cleaned up");
      assert.equal(new Set(clones.map((c) => c.dir)).size, 3, "Each preview must receive a distinct cacheDir");
      const seedIno = statSync(path.join(privateSeed, "deps", "_metadata.json"), { bigint: true }).ino;
      const seedSvelteIno = statSync(path.join(privateSeed, "_svelte_metadata.json"), { bigint: true }).ino;
      for (const clone of clones) {
        assert.equal(hasSeedArtifacts(clone.dir), true);
        // _svelte_metadata.json must be copied (separate inode) because vite-plugin-svelte rewrites it in place.
        assert.notEqual(statSync(path.join(clone.dir, "_svelte_metadata.json"), { bigint: true }).ino, seedSvelteIno);
      }
      // Subsequent call must reuse the existing published seed without rebuilding it.
      const warmClone = await preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed, warmSeed });
      try {
        assert.equal(warmCalls, 3);
        assert.equal(statSync(path.join(privateSeed, "deps", "_metadata.json"), { bigint: true }).ino, seedIno);
      } finally {
        warmClone.cleanup();
      }
    } finally {
      for (const clone of clones) clone.cleanup();
    }
    for (const clone of clones) {
      assert.equal(existsSync(clone.dir), false, `Expected clone ${clone.dir} to be removed on cleanup`);
    }
    assert.equal(isSeedReady(privateSeed), true, "Published seed must remain intact after clone cleanup");
  }
);

test(
  "preparePreviewCache self-heals a broken seed dir without .ready and retries a mid-clone invalidation (#2156)",
  { timeout: 30_000 },
  async (t) => {
    const nodeModules = path.join(nextRoot, "node_modules");
    const seedName = `.vite-test-heal-seed-${process.pid}-${Date.now()}`;
    const targetSeed = path.join(nodeModules, seedName);
    t.after(() => cleanupMatchingEntries(nodeModules, seedName));

    // Seed dir exists and is non-empty, but lacks .ready (e.g., interrupted manual or pruner rm).
    mkdirSync(path.join(targetSeed, "deps"), { recursive: true });
    writeFileSync(path.join(targetSeed, "deps", "stale.js"), "broken");

    let warmCalls = 0;
    const healed = await preparePreviewCache(nextRoot, t.signal, {
      seedDir: targetSeed,
      async warmSeed(stagingDir) {
        warmCalls++;
        writeMinimalSeedFiles(stagingDir);
      },
    });
    try {
      assert.equal(warmCalls, 1);
      assert.equal(isSeedReady(targetSeed), true);
      assert.equal(existsSync(path.join(targetSeed, "deps", "stale.js")), false);
      assert.deepEqual(
        readdirSync(nodeModules).filter((name) => name.startsWith(seedName)),
        [seedName],
        "Quarantined broken seed dir must be removed"
      );
      assert.equal(hasSeedArtifacts(healed.dir), true);
    } finally {
      healed.cleanup();
    }

    // Simulate a concurrent pruner removing the seed right during clone attempt 1: retry must recover once.
    const seenRunDirs = [];
    let cloneAttempts = 0;
    const recovered = await preparePreviewCache(nextRoot, t.signal, {
      seedDir: targetSeed,
      async warmSeed(stagingDir) {
        warmCalls++;
        writeMinimalSeedFiles(stagingDir);
      },
      cloneSeed(seedDir, runDir, runOwner) {
        cloneAttempts++;
        seenRunDirs.push(runDir);
        cloneSeedToRunDir(seedDir, runDir, runOwner);
        if (cloneAttempts === 1) rmSync(seedDir, { recursive: true, force: true });
      },
    });
    try {
      assert.equal(cloneAttempts, 2);
      assert.equal(warmCalls, 2);
      assert.equal(existsSync(seenRunDirs[0]), false, "Incomplete first clone dir must be cleaned up before retry");
      assert.equal(hasSeedArtifacts(recovered.dir), true);
      assert.equal(isSeedReady(targetSeed), true);
    } finally {
      recovered.cleanup();
    }

    // If the retry also produces an incomplete clone (missing referenced chunk), preparePreviewCache must fail loudly.
    const failedRunDirs = [];
    await assert.rejects(
      preparePreviewCache(nextRoot, t.signal, {
        seedDir: targetSeed,
        cloneSeed(seedDir, runDir, runOwner) {
          failedRunDirs.push(runDir);
          cloneSeedToRunDir(seedDir, runDir, runOwner);
          rmSync(path.join(runDir, "deps", "svelte.js"), { force: true });
        },
      }),
      /Cloned Vite cache from .* is incomplete/
    );
    assert.equal(failedRunDirs.length, 2);
    for (const dir of failedRunDirs) {
      assert.equal(existsSync(dir), false, `Failed clone ${dir} must be cleaned up`);
    }
  }
);

test("publishStagingSeed backs off across transient Windows busy errors and throws after budget expires (#2156)", async (t) => {
  const tempRoot = mkdtempSync(path.join(tmpdir(), "wgse-vite-winbusy-"));
  t.after(() => rmSync(tempRoot, { recursive: true, force: true }));

  const stagingDir = path.join(tempRoot, "seed.tmp-1");
  const seedDir = path.join(tempRoot, "seed");
  writeMinimalSeedFiles(stagingDir);
  writeFileSync(path.join(stagingDir, SEED_READY_FILE), "{}");

  const delays = [];
  let attempts = 0;
  await publishStagingSeed(stagingDir, seedDir, {
    platform: "win32",
    budgetMs: 5_000,
    initialDelayMs: 50,
    maxDelayMs: 500,
    async wait(ms) {
      delays.push(ms);
    },
    rename() {
      attempts++;
      if (attempts <= 5) {
        const error = new Error("busy");
        error.code = attempts % 2 === 0 ? "EPERM" : "EBUSY";
        throw error;
      }
    },
  });
  assert.equal(attempts, 6);
  assert.deepEqual(delays, [50, 100, 200, 400, 500]);

  // Exhausting the budget must rethrow the busy error loudly.
  let exhaustedAttempts = 0;
  await assert.rejects(
    publishStagingSeed(stagingDir, seedDir, {
      platform: "win32",
      budgetMs: 30,
      initialDelayMs: 15,
      maxDelayMs: 30,
      rename() {
        exhaustedAttempts++;
        const error = new Error("still busy");
        error.code = "EBUSY";
        throw error;
      },
    }),
    /still busy/
  );
  assert.ok(exhaustedAttempts >= 2, `Expected multiple retries before failing, got ${exhaustedAttempts}`);
});

test("#2156: competing warmers publish one complete seed even if a pruner visits while they are warming", async (t) => {
  // The pruner must rely on on-disk ownership, not the warmers’ process-local staging map.
  const { pruneStaleEntries } = await import("./vite-cache.mjs?pruner");
  const root = mkdtempSync(path.join(tmpdir(), "wgse-vite-schedule-"));
  t.after(() => rmSync(root, { force: true, recursive: true }));
  await exploreSchedules(({ hold }) => {
    const seedDir = cacheSeedPath(root);
    rmSync(path.dirname(seedDir), { force: true, recursive: true });
    mkdirSync(path.dirname(seedDir), { recursive: true });
    const winners = [];
    const readWinner = (dir) => {
      const metadata = JSON.parse(readFileSync(path.join(dir, "deps", "_metadata.json"), "utf8"));
      const svelte = JSON.parse(readFileSync(path.join(dir, "_svelte_metadata.json"), "utf8"));
      assert.equal(metadata.warmedBy, svelte.warmedBy);
      return metadata.warmedBy;
    };
    const warm = (name) => async () => {
      const clone = await preparePreviewCache(root, t.signal, {
        seedDir,
        async warmSeed(stagingDir) {
          mkdirSync(path.join(stagingDir, "deps"), { recursive: true });
          writeFileSync(path.join(stagingDir, "deps", "_metadata.json"), JSON.stringify({ warmedBy: name }));
          const aged = new Date(Date.now() - 25 * 60 * 60 * 1000);
          utimesSync(stagingDir, aged, aged);
          await hold(`${name}:finish-warming`);
          writeFileSync(path.join(stagingDir, "_svelte_metadata.json"), JSON.stringify({ warmedBy: name }));
        },
      });
      try {
        winners.push(readWinner(clone.dir));
      } finally {
        clone.cleanup();
      }
    };
    const readPublished = () => {
      if (!existsSync(seedDir)) return;
      assert.equal(isSeedReady(seedDir), true, "readers must not see a partially written seed");
      winners.push(readWinner(seedDir));
    };
    return {
      operations: {
        warmA: warm("A"),
        warmB: warm("B"),
        pruneAndRead() {
          pruneStaleEntries(root, seedDir, { force: true });
          readPublished();
        },
      },
      check(outcomes) {
        for (const { status, reason } of Object.values(outcomes)) assert.equal(status, "fulfilled", reason?.stack);
        readPublished();
        assert.equal(new Set(winners).size, 1, "warmers and readers must keep using the first published seed");
        assert.deepEqual(readdirSync(path.dirname(seedDir)), [path.basename(seedDir)]);
      },
    };
  });
});

test(
  "separate processes racing on a cold seed all start previews from the published winner (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const nodeModules = path.join(nextRoot, "node_modules");
    const cacheHelper = new URL("./vite-cache.mjs", import.meta.url).href;
    const previewHelper = new URL("./preview.mjs", import.meta.url).href;
    const realName = `.vite-test-race-real-${process.pid}-${Date.now()}`;
    const realSeed = path.join(nodeModules, realName);
    t.after(() => cleanupMatchingEntries(nodeModules, realName));

    const previewWorkerScript = `
      import { spawn } from "node:child_process";
      import { once } from "node:events";
      import { statSync } from "node:fs";
      import path from "node:path";
      import { preparePreviewCache } from ${JSON.stringify(cacheHelper)};
      import { startPreview } from ${JSON.stringify(previewHelper)};

      const root = ${JSON.stringify(nextRoot)};
      function waitForContinue() {
        return new Promise((resolve) => {
          const onMessage = (message) => {
            if (message?.type === "continue") {
              process.off("message", onMessage);
              resolve();
            }
          };
          process.on("message", onMessage);
        });
      }

      process.once("message", async (msg) => {
        const controller = new AbortController();
        const hooks = [];
        let clone = null;
        let enteredCold = false;
        try {
          clone = await preparePreviewCache(root, controller.signal, {
            seedDir: msg.seedDir,
            async warmSeed(stagingDir) {
              enteredCold = true;
              const release = waitForContinue();
              process.send({ type: "warming", pid: process.pid });
              await release;
              const warmer = spawn(
                process.execPath,
                ["scripts/dev.mjs", "--warm-cache", "--cache-dir", stagingDir],
                { cwd: root, stdio: ["ignore", "pipe", "pipe"] }
              );
              let warmLogs = "";
              warmer.stdout.on("data", (chunk) => {
                warmLogs += chunk;
              });
              warmer.stderr.on("data", (chunk) => {
                warmLogs += chunk;
              });
              const onAbort = () => {
                if (warmer.exitCode === null && warmer.signalCode === null) warmer.kill("SIGKILL");
              };
              controller.signal.addEventListener("abort", onAbort, { once: true });
              try {
                const [code, exitSignal] = await once(warmer, "exit");
                if (code !== 0) {
                  throw new Error(\`Real warm-cache failed (code=\${code}, signal=\${exitSignal}):\\n\${warmLogs}\`);
                }
              } finally {
                controller.signal.removeEventListener("abort", onAbort);
                onAbort();
              }
            },
          });
          const runMetaPath = path.join(clone.dir, "deps", "_metadata.json");
          const preStartMetaIno = statSync(runMetaPath, { bigint: true }).ino;
          const url = await startPreview(
            { signal: controller.signal, after: (hook) => hooks.push(hook) },
            ["--cache-dir", clone.dir, "--mock-speed", "10"]
          );
          const res = await fetch(\`\${url}/next/src/main.ts\`);
          const body = await res.text();
          const runMetaIno = statSync(runMetaPath, { bigint: true }).ino;
          process.send({
            type: "done",
            pid: process.pid,
            enteredCold,
            status: res.status,
            runDir: clone.dir,
            usedCopyFallback: clone.usedCopyFallback,
            preStartMetaIno,
            runMetaIno,
            hasDeps: body.includes("/deps/"),
          });
        } catch (error) {
          process.send({ type: "error", pid: process.pid, message: error?.stack || String(error) });
        } finally {
          controller.abort();
          await Promise.all(hooks.map((hook) => hook()));
          clone?.cleanup();
          process.exit(0);
        }
      });
      process.send({ type: "ready" });
    `;

    const previewWorkers = Array.from({ length: 3 }, () =>
      spawn(process.execPath, ["--input-type=module", "-e", previewWorkerScript], {
        stdio: ["ignore", "ignore", "pipe", "ipc"],
        // The workers report file identities as BigInt, which JSON messages can't carry.
        serialization: "advanced",
      })
    );
    const previewStderr = new Map();
    for (const worker of previewWorkers) {
      previewStderr.set(worker.pid, "");
      worker.stderr.on("data", (chunk) => {
        previewStderr.set(worker.pid, previewStderr.get(worker.pid) + chunk);
      });
    }
    const previewExits = previewWorkers.map(waitForExit);
    t.after(async () => {
      for (const worker of previewWorkers) {
        if (worker.exitCode === null && worker.signalCode === null) worker.kill("SIGKILL");
      }
      await Promise.all(previewExits);
    });
    await Promise.all(previewWorkers.map((worker) => nextMessage(worker)));

    const warmingMessagesPromise = Promise.all(previewWorkers.map((worker) => nextMessage(worker)));
    for (const worker of previewWorkers) {
      worker.send({ type: "run", seedDir: realSeed });
    }
    const warmingMessages = await warmingMessagesPromise;
    for (const msg of warmingMessages) {
      assert.equal(
        msg.type,
        "warming",
        `Expected worker ${msg.pid} to enter cold warmSeed before publication: ${msg.message || previewStderr.get(msg.pid)}`
      );
    }
    assert.equal(isSeedReady(realSeed), false, "Seed must still be unpublished while workers wait at the cold barrier");

    const previewRepliesPromise = Promise.all(previewWorkers.map((worker) => nextMessage(worker)));
    for (const worker of previewWorkers) {
      worker.send({ type: "continue" });
    }
    const previewReplies = await previewRepliesPromise;
    await Promise.all(previewExits);

    const coldEntries = previewReplies.filter((reply) => reply.enteredCold).length;
    assert.ok(
      coldEntries >= 2,
      `Expected at least two workers to enter cold seed preparation before publication, got ${coldEntries}`
    );

    const realSeedIno = statSync(path.join(realSeed, "deps", "_metadata.json"), { bigint: true }).ino;
    for (const reply of previewReplies) {
      assert.equal(
        reply.type,
        "done",
        `Preview worker ${reply.pid} failed: ${reply.message || previewStderr.get(reply.pid)}`
      );
      assert.equal(reply.status, 200);
      assert.equal(reply.hasDeps, true);
      if (!reply.usedCopyFallback) {
        assert.equal(
          reply.preStartMetaIno,
          realSeedIno,
          "Hardlinked clone deps/_metadata.json must share the published seed inode"
        );
      }
      assert.equal(
        reply.runMetaIno,
        reply.preStartMetaIno,
        "Live preview must reuse its cloned seed without re-optimizing"
      );
      assert.equal(existsSync(reply.runDir), false, "Preview clone dir must be cleaned up on exit");
    }
    assert.equal(isSeedReady(realSeed), true);
    assert.deepEqual(
      readdirSync(nodeModules).filter((name) => name.startsWith(realName)),
      [realName],
      "Only the single published real seed directory must remain"
    );
  }
);
