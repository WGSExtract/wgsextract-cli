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

    const clones = await Promise.all([
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed }),
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed }),
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed }),
    ]);
    try {
      assert.equal(isSeedReady(privateSeed), true);
      assert.equal(existsSync(path.join(privateSeed, SEED_READY_FILE)), true);
      const seedEntries = readdirSync(nodeModules).filter((name) => name.startsWith(seedName));
      assert.deepEqual(seedEntries, [seedName], "Loser staging directories must be cleaned up");
      assert.equal(new Set(clones.map((c) => c.dir)).size, 3, "Each preview must receive a distinct cacheDir");
      const seedIno = statSync(path.join(privateSeed, "deps", "_metadata.json")).ino;
      const seedSvelteIno = statSync(path.join(privateSeed, "_svelte_metadata.json")).ino;
      for (const clone of clones) {
        assert.equal(hasSeedArtifacts(clone.dir), true);
        // _svelte_metadata.json must be copied (separate inode) because vite-plugin-svelte rewrites it in place.
        assert.notEqual(statSync(path.join(clone.dir, "_svelte_metadata.json")).ino, seedSvelteIno);
      }
      // Subsequent call must reuse the existing published seed without rebuilding it.
      const warmClone = await preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed });
      try {
        assert.equal(statSync(path.join(privateSeed, "deps", "_metadata.json")).ino, seedIno);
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

test(
  "separate processes racing on a cold seed publish one complete seed, never expose a partial seed, and start previews (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const nodeModules = path.join(nextRoot, "node_modules");
    const cacheHelper = new URL("./vite-cache.mjs", import.meta.url).href;
    const previewHelper = new URL("./preview.mjs", import.meta.url).href;

    // Part A: 6 separate processes race simultaneously on a cold synthetic seed while a continuous reader
    // polls the seed path to verify that no partial seed (missing .ready or mismatched files) is ever observed.
    const synthName = `.vite-test-race-synth-${process.pid}-${Date.now()}`;
    const synthSeed = path.join(nodeModules, synthName);
    t.after(() => cleanupMatchingEntries(nodeModules, synthName));

    const readerScript = `
      import { existsSync, readFileSync } from "node:fs";
      import path from "node:path";
      import { SEED_READY_FILE } from ${JSON.stringify(cacheHelper)};

      const seedDir = ${JSON.stringify(synthSeed)};
      let stopping = false;
      let readyObservations = 0;
      const partialErrors = [];
      let firstWinner = null;

      process.once("message", () => {
        stopping = true;
      });
      process.send({ type: "ready" });

      while (!stopping) {
        if (existsSync(seedDir)) {
          try {
            if (!existsSync(path.join(seedDir, SEED_READY_FILE))) {
              partialErrors.push("Observed seedDir without completion file " + SEED_READY_FILE);
            } else {
              const ready = JSON.parse(readFileSync(path.join(seedDir, SEED_READY_FILE), "utf8"));
              const meta = JSON.parse(readFileSync(path.join(seedDir, "deps", "_metadata.json"), "utf8"));
              const svelte = JSON.parse(readFileSync(path.join(seedDir, "_svelte_metadata.json"), "utf8"));
              if (ready.pid !== meta.warmedBy || meta.warmedBy !== svelte.warmedBy) {
                partialErrors.push("Inconsistent seed files: " + JSON.stringify({ ready, meta, svelte }));
              } else {
                if (firstWinner === null) firstWinner = meta.warmedBy;
                else if (firstWinner !== meta.warmedBy) {
                  partialErrors.push("Published seed changed winner from " + firstWinner + " to " + meta.warmedBy);
                }
                readyObservations++;
              }
            }
          } catch (error) {
            partialErrors.push("Error reading published seed: " + String(error));
          }
        }
        await new Promise((resolve) => setImmediate(resolve));
      }
      process.send({ type: "summary", readyObservations, partialErrors, firstWinner }, () => process.exit(0));
    `;

    const warmerScript = `
      import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
      import path from "node:path";
      import { hasSeedArtifacts, preparePreviewCache } from ${JSON.stringify(cacheHelper)};

      const root = ${JSON.stringify(nextRoot)};
      let clone = null;
      process.on("message", async (msg) => {
        if (msg.type === "stop") {
          clone?.cleanup();
          process.exit(0);
        }
        if (msg.type !== "run") return;
        try {
          clone = await preparePreviewCache(root, new AbortController().signal, {
            seedDir: msg.seedDir,
            async warmSeed(stagingDir) {
              mkdirSync(path.join(stagingDir, "deps"), { recursive: true });
              writeFileSync(path.join(stagingDir, "deps", "_metadata.json"), JSON.stringify({ warmedBy: process.pid }));
              await new Promise((resolve) => setTimeout(resolve, 25));
              writeFileSync(path.join(stagingDir, "_svelte_metadata.json"), JSON.stringify({ warmedBy: process.pid }));
            },
          });
          const meta = JSON.parse(readFileSync(path.join(clone.dir, "deps", "_metadata.json"), "utf8"));
          process.send({
            type: "done",
            pid: process.pid,
            runDir: clone.dir,
            cloneReady: hasSeedArtifacts(clone.dir),
            observedWinner: meta.warmedBy,
          });
        } catch (error) {
          process.send({ type: "error", pid: process.pid, message: error?.stack || String(error) });
        }
      });
      process.send({ type: "ready", pid: process.pid });
    `;

    const workerCount = 6;
    const reader = spawn(process.execPath, ["--input-type=module", "-e", readerScript], {
      stdio: ["ignore", "ignore", "pipe", "ipc"],
    });
    let readerStderr = "";
    reader.stderr.on("data", (chunk) => {
      readerStderr += chunk;
    });
    const workers = [];
    const stderrByPid = new Map();
    t.after(async () => {
      for (const child of [reader, ...workers]) {
        if (child.exitCode === null && child.signalCode === null) {
          try {
            child.send({ type: "stop" });
          } catch {
            child.kill("SIGKILL");
          }
        }
      }
      await Promise.all([reader, ...workers].map(waitForExit));
    });

    for (let i = 0; i < workerCount; i++) {
      const worker = spawn(process.execPath, ["--input-type=module", "-e", warmerScript], {
        stdio: ["ignore", "ignore", "pipe", "ipc"],
      });
      stderrByPid.set(worker.pid, "");
      worker.stderr.on("data", (chunk) => {
        stderrByPid.set(worker.pid, stderrByPid.get(worker.pid) + chunk);
      });
      workers.push(worker);
    }
    await Promise.all([nextMessage(reader), ...workers.map((worker) => nextMessage(worker))]);

    const repliesPromise = Promise.all(workers.map((worker) => nextMessage(worker)));
    for (const worker of workers) {
      worker.send({ type: "run", seedDir: synthSeed });
    }
    const replies = await repliesPromise;

    const readerSummaryPromise = nextMessage(reader);
    reader.send({ type: "stop" });
    const readerSummary = await readerSummaryPromise;

    assert.equal(readerSummary.type, "summary", readerStderr);
    assert.deepEqual(readerSummary.partialErrors, [], `Reader observed partial/corrupt seed: ${readerStderr}`);
    assert.ok(readerSummary.readyObservations > 0, "Reader must have observed the published seed");

    const publishedReady = JSON.parse(readFileSync(path.join(synthSeed, SEED_READY_FILE), "utf8"));
    const publishedMeta = JSON.parse(readFileSync(path.join(synthSeed, "deps", "_metadata.json"), "utf8"));
    assert.equal(publishedReady.pid, publishedMeta.warmedBy);
    assert.equal(readerSummary.firstWinner, publishedMeta.warmedBy);
    assert.deepEqual(
      readdirSync(nodeModules).filter((name) => name.startsWith(synthName)),
      [synthName],
      "Only the single published seed directory must remain"
    );

    for (const reply of replies) {
      assert.equal(reply.type, "done", `Worker ${reply.pid} failed: ${reply.message || stderrByPid.get(reply.pid)}`);
      assert.equal(reply.cloneReady, true);
      assert.equal(reply.observedWinner, publishedMeta.warmedBy, "All clones must come from the one published seed");
    }
    assert.equal(new Set(replies.map((reply) => reply.runDir)).size, workerCount);

    const workerExits = workers.map(waitForExit);
    for (const worker of workers) worker.send({ type: "stop" });
    await Promise.all(workerExits);

    // Part B: 3 separate processes race on a fresh real cold seed and each starts a live preview that reuses it.
    const realName = `.vite-test-race-real-${process.pid}-${Date.now()}`;
    const realSeed = path.join(nodeModules, realName);
    t.after(() => cleanupMatchingEntries(nodeModules, realName));

    const previewWorkerScript = `
      import { statSync } from "node:fs";
      import path from "node:path";
      import { preparePreviewCache } from ${JSON.stringify(cacheHelper)};
      import { startPreview } from ${JSON.stringify(previewHelper)};

      const root = ${JSON.stringify(nextRoot)};
      process.once("message", async (msg) => {
        const controller = new AbortController();
        const hooks = [];
        let clone = null;
        try {
          clone = await preparePreviewCache(root, controller.signal, { seedDir: msg.seedDir });
          const runMetaPath = path.join(clone.dir, "deps", "_metadata.json");
          const preStartMetaIno = statSync(runMetaPath).ino;
          const url = await startPreview(
            { signal: controller.signal, after: (hook) => hooks.push(hook) },
            ["--cache-dir", clone.dir, "--mock-speed", "10"]
          );
          const res = await fetch(\`\${url}/next/src/main.ts\`);
          const body = await res.text();
          const runMetaIno = statSync(runMetaPath).ino;
          process.send({
            type: "done",
            pid: process.pid,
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

    const previewRepliesPromise = Promise.all(previewWorkers.map((worker) => nextMessage(worker)));
    for (const worker of previewWorkers) {
      worker.send({ type: "run", seedDir: realSeed });
    }
    const previewReplies = await previewRepliesPromise;
    await Promise.all(previewExits);

    const realSeedIno = statSync(path.join(realSeed, "deps", "_metadata.json")).ino;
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
