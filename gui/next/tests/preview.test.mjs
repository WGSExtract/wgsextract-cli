import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { hostname } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { startPreview } from "./preview.mjs";
import {
  cacheSeedPath,
  hasSeedArtifacts,
  isSeedReady,
  preparePreviewCache,
  rootCacheTag,
  SEED_READY_FILE,
} from "./vite-cache.mjs";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));

async function stopsAnswering(url) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (!(await fetch(`${url}/v1/library`).catch(() => null))) return true;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return false;
}

async function getDeadPid() {
  const child = spawn(process.execPath, ["-e", "process.exit(0)"], { stdio: "ignore" });
  const deadPid = child.pid;
  await once(child, "exit");
  return deadPid;
}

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

async function runPruners(cacheHelper, currentSeed, count = 1) {
  const pruners = Array.from({ length: count }, () =>
    spawn(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `
      import { pruneStaleEntries } from ${JSON.stringify(cacheHelper)};
      pruneStaleEntries(${JSON.stringify(nextRoot)}, ${JSON.stringify(currentSeed)}, { force: true });
    `,
      ],
      { stdio: ["ignore", "ignore", "pipe"] }
    )
  );
  const results = await Promise.all(
    pruners.map(async (child) => {
      let stderr = "";
      child.stderr.on("data", (chunk) => {
        stderr += chunk;
      });
      const [code, signal] = await once(child, "exit");
      return { code, signal, stderr };
    })
  );
  for (const result of results) {
    assert.equal(result.signal, null, result.stderr);
    assert.equal(result.code, 0, result.stderr);
  }
}

test("a preview stops as soon as its test aborts (#2011)", { timeout: 30_000 }, async () => {
  const controller = new AbortController();
  const hooks = [];
  try {
    const url = await startPreview({ signal: controller.signal, after: (hook) => hooks.push(hook) });
    controller.abort();
    assert.equal(await stopsAnswering(url), true);
  } finally {
    controller.abort();
    await Promise.all(hooks.map((hook) => hook()));
  }
});

test("a preview stops when its test runner is killed (#2011)", { timeout: 30_000 }, async (t) => {
  const helper = new URL("./preview.mjs", import.meta.url).href;
  const runner = spawn(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `
    import { startPreview } from ${JSON.stringify(helper)};
    console.log(await startPreview({ signal: new AbortController().signal, after() {} }));
    setInterval(() => {}, 1000);
  `,
    ],
    { stdio: ["ignore", "pipe", "inherit"] }
  );
  const runnerExit = once(runner, "exit");
  t.after(async () => {
    if (runner.exitCode === null && runner.signalCode === null) runner.kill("SIGKILL");
    await runnerExit;
  });
  const outcome = await Promise.race([
    once(runner.stdout, "data").then(([chunk]) => ({ url: chunk.toString().trim() })),
    runnerExit.then(([code, signal]) => ({ code, signal })),
  ]);
  assert.ok(
    "url" in outcome,
    `Preview runner exited before printing URL (code=${outcome.code}, signal=${outcome.signal})`
  );
  runner.kill("SIGKILL");
  await runnerExit;
  assert.equal(await stopsAnswering(outcome.url), true);
});

test(
  "a failed startPreview cleans up its preview without leaking the caller (#2133)",
  { timeout: 30_000 },
  async (t) => {
    const helper = new URL("./preview.mjs", import.meta.url).href;
    const runner = spawn(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `
    import assert from "node:assert/strict";
    import { startPreview } from ${JSON.stringify(helper)};
    const caller = () => ({ signal: new AbortController().signal, after() {} });
    await assert.rejects(
      startPreview(caller(), ["--mock-speed", "10"], { authorization: "Bearer deny" }, { attempts: 1 }),
      /Preview did not start:/
    );
    const nativeFetch = globalThis.fetch;
    const nonOkStatuses = [];
    let previewUrl = null;
    globalThis.fetch = async (input, init) => {
      const response = await nativeFetch(input, init);
      if (!response.ok) {
        nonOkStatuses.push(response.status);
        previewUrl = new URL(String(input)).origin;
      }
      return response;
    };
    try {
      await assert.rejects(
        startPreview(caller(), ["--mock-speed", "10"], { authorization: "Bearer deny" }),
        /Preview did not start:/
      );
    } finally {
      globalThis.fetch = nativeFetch;
    }
    assert.ok(nonOkStatuses.length > 0, "Expected second startPreview to receive a non-OK HTTP response");
    assert.equal(await nativeFetch(\`\${previewUrl}/v1/library\`).catch(() => null), null);
    console.log("cleaned");
  `,
      ],
      { stdio: ["ignore", "pipe", "pipe"] }
    );
    let stdout = "";
    let stderr = "";
    runner.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    runner.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    const runnerExit = once(runner, "exit");
    t.after(async () => {
      if (runner.exitCode === null && runner.signalCode === null) runner.kill("SIGKILL");
      await runnerExit;
    });
    // Without cleanup on readiness failure, the leaked dev.mjs child keeps the runner process open until killed.
    const [code, signal] = await runnerExit;
    assert.equal(signal, null, stderr);
    assert.equal(code, 0, stderr);
    assert.equal(stdout.trim(), "cleaned");
  }
);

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

test(
  "concurrent previews isolate their Vite caches and serve optimized Svelte modules without 504s (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const [urlA, urlB] = await Promise.all([startPreview(t), startPreview(t)]);
    const fetchOptimizedSvelte = async (baseUrl) => {
      const mainRes = await fetch(`${baseUrl}/next/src/main.ts`);
      assert.equal(mainRes.status, 200);
      const mainCode = await mainRes.text();
      const match = mainCode.match(/["'](\/next\/node_modules\/\.vite-test-run-[^"']+\/deps\/svelte\.js[^"']*)["']/);
      assert.ok(match, `Expected isolated Vite cacheDir URL in main.ts:\n${mainCode.slice(0, 400)}`);
      const depRes = await fetch(`${baseUrl}${match[1]}`);
      assert.equal(depRes.status, 200, `Unexpected status ${depRes.status} for ${match[1]}`);
      return match[1];
    };
    const [depUrlA, depUrlB] = await Promise.all([fetchOptimizedSvelte(urlA), fetchOptimizedSvelte(urlB)]);
    const cacheDirA = depUrlA.match(/\/(\.vite-test-run-[^/]+)\//)?.[1];
    const cacheDirB = depUrlB.match(/\/(\.vite-test-run-[^/]+)\//)?.[1];
    assert.ok(cacheDirA && cacheDirB);
    assert.notEqual(cacheDirA, cacheDirB, "Concurrent previews must not share a mutable Vite cacheDir");
  }
);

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

    // Part B: 3 separate processes race on a fresh real cold seed and each starts a live preview from its clone.
    const realName = `.vite-test-race-real-${process.pid}-${Date.now()}`;
    const realSeed = path.join(nodeModules, realName);
    t.after(() => cleanupMatchingEntries(nodeModules, realName));

    const previewWorkerScript = `
      import { preparePreviewCache } from ${JSON.stringify(cacheHelper)};
      import { startPreview } from ${JSON.stringify(previewHelper)};

      const root = ${JSON.stringify(nextRoot)};
      process.once("message", async (msg) => {
        const controller = new AbortController();
        const hooks = [];
        let clone = null;
        try {
          clone = await preparePreviewCache(root, controller.signal, { seedDir: msg.seedDir });
          const url = await startPreview(
            { signal: controller.signal, after: (hook) => hooks.push(hook) },
            ["--cache-dir", clone.dir, "--mock-speed", "10"]
          );
          const res = await fetch(\`\${url}/next/src/main.ts\`);
          const body = await res.text();
          process.send({ type: "done", pid: process.pid, status: res.status, runDir: clone.dir, hasDeps: body.includes("/deps/") });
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

    for (const reply of previewReplies) {
      assert.equal(
        reply.type,
        "done",
        `Preview worker ${reply.pid} failed: ${reply.message || previewStderr.get(reply.pid)}`
      );
      assert.equal(reply.status, 200);
      assert.equal(reply.hasDeps, true);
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

test(
  "concurrent pruneStaleEntries removes only provably dead run/staging dirs and preserves live ones (#2156)",
  { timeout: 30_000 },
  async (t) => {
    const stamp = `${process.pid}-${Date.now()}`;
    const nodeModules = path.join(nextRoot, "node_modules");
    const tag = rootCacheTag(nextRoot);
    const deadPid = await getDeadPid();
    const pastRunTime = new Date(Date.now() - 120_000);
    const pastSeedTime = new Date(Date.now() - 600_000);
    const ancientStagingTime = new Date(Date.now() - 25 * 60 * 60 * 1000);

    // Prepare a tiny ready seed so a separate child process can hold a live .vite-test-run-<tag>-* dir.
    const miniSeed = path.join(nodeModules, `.vite-test-prune-seed-${stamp}`);
    mkdirSync(path.join(miniSeed, "deps"), { recursive: true });
    writeFileSync(path.join(miniSeed, "deps", "_metadata.json"), "{}");
    writeFileSync(path.join(miniSeed, "_svelte_metadata.json"), "{}");
    writeFileSync(path.join(miniSeed, SEED_READY_FILE), JSON.stringify({ version: "v2", pid: process.pid }));

    const deadStaleRunDir = path.join(nodeModules, `.vite-test-run-${tag}-dead-stale-${stamp}`);
    const deadYoungRunDir = path.join(nodeModules, `.vite-test-run-${tag}-dead-young-${stamp}`);
    const unownedOldRunDir = path.join(nodeModules, `.vite-test-run-${tag}-unowned-old-${stamp}`);
    const otherHostRunDir = path.join(nodeModules, `.vite-test-run-${tag}-other-host-${stamp}`);
    const deadFreshStagingDir = path.join(nodeModules, `.vite-test-seed-${tag}-dead-${stamp}.tmp-${deadPid}-dead`);
    const otherHostStagingDir = path.join(nodeModules, `.vite-test-seed-${tag}-other-${stamp}.tmp-${deadPid}-other`);
    const unownedRecentStagingDir = path.join(nodeModules, `.vite-test-seed-${tag}-unowned-recent-${stamp}.tmp-2-new`);
    const unownedAncientStagingDir = path.join(nodeModules, `.vite-test-seed-${tag}-unowned-old-${stamp}.tmp-1-old`);
    const stalePublishedSeedDir = path.join(nodeModules, `.vite-test-seed-${tag}-oldpublished-${stamp}`);
    const freshPublishedSeedDir = path.join(nodeModules, `.vite-test-seed-${tag}-newpublished-${stamp}`);
    const allFixtureDirs = [
      miniSeed,
      deadStaleRunDir,
      deadYoungRunDir,
      unownedOldRunDir,
      otherHostRunDir,
      deadFreshStagingDir,
      otherHostStagingDir,
      unownedRecentStagingDir,
      unownedAncientStagingDir,
      stalePublishedSeedDir,
      freshPublishedSeedDir,
    ];

    for (const dir of allFixtureDirs.slice(1)) {
      mkdirSync(path.join(dir, "deps"), { recursive: true });
    }
    writeFileSync(
      path.join(deadStaleRunDir, ".owner.json"),
      JSON.stringify({ token: "dead-stale", hostname: hostname(), pid: deadPid, startedAt: pastRunTime.getTime() })
    );
    utimesSync(deadStaleRunDir, pastRunTime, pastRunTime);

    writeFileSync(
      path.join(deadYoungRunDir, ".owner.json"),
      JSON.stringify({ token: "dead-young", hostname: hostname(), pid: deadPid, startedAt: Date.now() })
    );

    utimesSync(unownedOldRunDir, pastRunTime, pastRunTime);

    writeFileSync(
      path.join(otherHostRunDir, ".owner.json"),
      JSON.stringify({
        token: "other-host",
        hostname: "other-host.invalid",
        pid: deadPid,
        startedAt: pastRunTime.getTime(),
      })
    );
    utimesSync(otherHostRunDir, pastRunTime, pastRunTime);

    writeFileSync(
      path.join(deadFreshStagingDir, ".owner.json"),
      JSON.stringify({ token: "dead-staging", hostname: hostname(), pid: deadPid, startedAt: Date.now() })
    );

    writeFileSync(
      path.join(otherHostStagingDir, ".owner.json"),
      JSON.stringify({
        token: "other-host-staging",
        hostname: "other-host.invalid",
        pid: deadPid,
        startedAt: ancientStagingTime.getTime(),
      })
    );
    utimesSync(otherHostStagingDir, ancientStagingTime, ancientStagingTime);

    utimesSync(unownedRecentStagingDir, pastSeedTime, pastSeedTime);
    utimesSync(unownedAncientStagingDir, ancientStagingTime, ancientStagingTime);
    utimesSync(stalePublishedSeedDir, pastSeedTime, pastSeedTime);

    const cacheHelper = new URL("./vite-cache.mjs", import.meta.url).href;
    const holder = spawn(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `
      import { preparePreviewCache } from ${JSON.stringify(cacheHelper)};
      const clone = await preparePreviewCache(${JSON.stringify(nextRoot)}, new AbortController().signal, {
        seedDir: ${JSON.stringify(miniSeed)},
      });
      process.send({ type: "ready", runDir: clone.dir });
      process.once("message", () => {
        clone.cleanup();
        process.exit(0);
      });
    `,
      ],
      { stdio: ["ignore", "ignore", "pipe", "ipc"] }
    );
    const holderExit = once(holder, "exit");
    t.after(async () => {
      if (holder.exitCode === null && holder.signalCode === null) holder.kill("SIGKILL");
      await holderExit;
      for (const dir of allFixtureDirs) {
        rmSync(dir, { recursive: true, force: true });
      }
    });
    const holderMsg = await nextMessage(holder);
    assert.equal(holderMsg.type, "ready");
    const liveRunDir = holderMsg.runDir;
    assert.equal(existsSync(liveRunDir), true);
    // Even if a live process's run dir is older than the stale threshold, pruning must never remove it.
    utimesSync(liveRunDir, pastRunTime, pastRunTime);

    const currentSeed = cacheSeedPath(nextRoot);
    await runPruners(cacheHelper, currentSeed, 4);

    assert.equal(existsSync(liveRunDir), true, "pruneStaleEntries must never delete a live process's runDir");
    assert.equal(
      existsSync(deadYoungRunDir),
      true,
      "pruneStaleEntries must not delete a runDir younger than threshold"
    );
    assert.equal(existsSync(unownedOldRunDir), true, "pruneStaleEntries must not delete a runDir without an owner");
    assert.equal(existsSync(otherHostRunDir), true, "pruneStaleEntries must not delete another host's runDir");
    assert.equal(
      existsSync(otherHostStagingDir),
      true,
      "pruneStaleEntries must not delete another host's staging dir regardless of age"
    );
    assert.equal(
      existsSync(unownedRecentStagingDir),
      true,
      "pruneStaleEntries must not delete an unowned staging dir younger than 24 h"
    );
    assert.equal(existsSync(freshPublishedSeedDir), true, "pruneStaleEntries must not delete a fresh published seed");
    assert.equal(existsSync(deadStaleRunDir), false, "pruneStaleEntries must remove a dead process's stale runDir");
    assert.equal(
      existsSync(deadFreshStagingDir),
      false,
      "pruneStaleEntries must remove a dead same-host staging dir regardless of age"
    );
    assert.equal(
      existsSync(unownedAncientStagingDir),
      false,
      "pruneStaleEntries must remove an unowned staging dir older than 24 h"
    );
    assert.equal(existsSync(stalePublishedSeedDir), false, "pruneStaleEntries must remove a stale published seed dir");

    holder.send({ type: "stop" });
    await holderExit;
    assert.equal(existsSync(liveRunDir), false, "Live process must clean up its own runDir on exit");
  }
);

test(
  "pruneStaleEntries preserves an aged staging dir owned by a live warmer and removes it after exit (#2156)",
  { timeout: 30_000 },
  async (t) => {
    const stamp = `${process.pid}-${Date.now()}`;
    const nodeModules = path.join(nextRoot, "node_modules");
    const tag = rootCacheTag(nextRoot);
    const seedName = `.vite-test-seed-${tag}-live-staging-${stamp}`;
    const targetSeed = path.join(nodeModules, seedName);
    const currentSeed = cacheSeedPath(nextRoot);
    const cacheHelper = new URL("./vite-cache.mjs", import.meta.url).href;

    const warmer = spawn(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `
      import { preparePreviewCache } from ${JSON.stringify(cacheHelper)};
      await preparePreviewCache(${JSON.stringify(nextRoot)}, new AbortController().signal, {
        seedDir: ${JSON.stringify(targetSeed)},
        async warmSeed(stagingDir) {
          process.send({ type: "warming", stagingDir });
          await new Promise((resolve) => process.once("message", resolve));
        },
      });
    `,
      ],
      { stdio: ["ignore", "ignore", "pipe", "ipc"] }
    );
    let warmerStderr = "";
    warmer.stderr.on("data", (chunk) => {
      warmerStderr += chunk;
    });
    const warmerExit = once(warmer, "exit");
    t.after(async () => {
      if (warmer.exitCode === null && warmer.signalCode === null) warmer.kill("SIGKILL");
      await warmerExit;
      cleanupMatchingEntries(nodeModules, seedName);
    });

    const msg = await nextMessage(warmer);
    assert.equal(msg.type, "warming", warmerStderr);
    const liveStagingDir = msg.stagingDir;
    assert.equal(existsSync(liveStagingDir), true);

    const ownerPath = path.join(liveStagingDir, ".owner.json");
    const owner = JSON.parse(readFileSync(ownerPath, "utf8"));
    assert.equal(owner.hostname, hostname());
    assert.equal(owner.pid, warmer.pid);

    // Backdate mtime beyond both the 5-minute seed threshold and the 24-hour unowned staging threshold.
    const agedTime = new Date(Date.now() - 25 * 60 * 60 * 1000);
    utimesSync(liveStagingDir, agedTime, agedTime);

    await runPruners(cacheHelper, currentSeed);
    assert.equal(warmer.exitCode, null, `Warmer exited unexpectedly: ${warmerStderr}`);
    assert.equal(warmer.signalCode, null, `Warmer was signalled unexpectedly: ${warmerStderr}`);
    assert.equal(
      existsSync(liveStagingDir),
      true,
      "pruneStaleEntries must leave an aged staging dir intact while its owning warmer is alive"
    );
    assert.equal(existsSync(ownerPath), true);

    // Abruptly terminate the warmer so it leaves the staging dir behind without running finally cleanup.
    warmer.kill("SIGKILL");
    await warmerExit;
    assert.equal(existsSync(liveStagingDir), true, "Orphaned staging dir remains after abrupt warmer exit");

    await runPruners(cacheHelper, currentSeed);
    assert.equal(
      existsSync(liveStagingDir),
      false,
      "pruneStaleEntries must remove the staging dir once its owning warmer has exited"
    );
  }
);
