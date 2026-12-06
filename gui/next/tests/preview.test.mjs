import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { hostname } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { startPreview } from "./preview.mjs";
import { cacheSeedPath, isSeedReady, preparePreviewCache, rootCacheTag, withSeedLock } from "./vite-cache.mjs";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));

async function stopsAnswering(url) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (!(await fetch(`${url}/v1/library`).catch(() => null))) return true;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return false;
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
  "preparePreviewCache warms a shared seed once under lock, recovers stale locks, and cleans up clones (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const privateSeed = path.join(nextRoot, "node_modules", `.vite-test-unit-seed-${process.pid}-${Date.now()}`);
    const lockDir = `${privateSeed}.lock`;
    t.after(() => {
      rmSync(privateSeed, { recursive: true, force: true });
      rmSync(lockDir, { recursive: true, force: true });
      rmSync(`${lockDir}.reclaim`, { recursive: true, force: true });
    });
    // Simulate a legacy stale directory lock left behind by a dead process on this host.
    mkdirSync(lockDir, { recursive: true });
    writeFileSync(path.join(lockDir, ".owner.json"), JSON.stringify({ hostname: hostname(), pid: 0 }));

    const clones = await Promise.all([
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed }),
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed }),
      preparePreviewCache(nextRoot, t.signal, { seedDir: privateSeed }),
    ]);
    try {
      assert.equal(isSeedReady(privateSeed), true);
      assert.equal(existsSync(lockDir), false, "Seed lock must be released after warming");
      assert.equal(new Set(clones.map((c) => c.dir)).size, 3, "Each preview must receive a distinct cacheDir");
      const seedIno = statSync(path.join(privateSeed, "deps", "_metadata.json")).ino;
      const seedSvelteIno = statSync(path.join(privateSeed, "_svelte_metadata.json")).ino;
      for (const clone of clones) {
        assert.equal(isSeedReady(clone.dir), true);
        // _svelte_metadata.json must be copied (separate inode) because vite-plugin-svelte rewrites it in place.
        assert.notEqual(statSync(path.join(clone.dir, "_svelte_metadata.json")).ino, seedSvelteIno);
      }
      // Subsequent call must reuse the existing seed without rebuilding it.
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
    assert.equal(isSeedReady(privateSeed), true, "Shared seed must remain intact after clone cleanup");
  }
);

async function getDeadPid() {
  const child = spawn(process.execPath, ["-e", "process.exit(0)"], { stdio: "ignore" });
  const deadPid = child.pid;
  await once(child, "exit");
  return deadPid;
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

test(
  "separate processes racing on a stale seed lock reclaim atomically, warm once, and never delete a live lock (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const cacheHelper = new URL("./vite-cache.mjs", import.meta.url).href;
    const workerScript = `
      import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
      import { hostname } from "node:os";
      import path from "node:path";
      import { isSeedReady, preparePreviewCache } from ${JSON.stringify(cacheHelper)};

      const root = ${JSON.stringify(nextRoot)};
      let currentClone = null;

      process.on("message", async (msg) => {
        if (msg.type === "cleanup") {
          currentClone?.cleanup();
          currentClone = null;
          process.send({ type: "cleaned" });
          return;
        }
        if (msg.type === "stop") {
          currentClone?.cleanup();
          process.exit(0);
        }
        if (msg.type !== "run") return;
        const lockPath = \`\${msg.seedDir}.lock\`;
        let warmed = false;
        let lockIntact = true;
        let lockOwner = null;
        try {
          currentClone = await preparePreviewCache(root, new AbortController().signal, {
            seedDir: msg.seedDir,
            async warmSeed(stagingDir) {
              warmed = true;
              const initial = JSON.parse(readFileSync(lockPath, "utf8"));
              lockOwner = initial;
              if (
                initial.pid !== process.pid ||
                initial.hostname !== hostname() ||
                typeof initial.token !== "string" ||
                !initial.token ||
                typeof initial.startedAt !== "number"
              ) {
                lockIntact = false;
              }
              for (let i = 0; i < 8; i++) {
                await new Promise((resolve) => setTimeout(resolve, 15));
                try {
                  const current = JSON.parse(readFileSync(lockPath, "utf8"));
                  if (current.token !== initial.token || current.pid !== process.pid) {
                    lockIntact = false;
                  }
                } catch {
                  lockIntact = false;
                }
              }
              mkdirSync(path.join(stagingDir, "deps"), { recursive: true });
              writeFileSync(path.join(stagingDir, "deps", "_metadata.json"), JSON.stringify({ warmedBy: process.pid }));
              writeFileSync(path.join(stagingDir, "_svelte_metadata.json"), "{}");
            },
          });
          process.send({
            type: "done",
            pid: process.pid,
            warmed,
            lockIntact,
            lockOwner,
            runDir: currentClone.dir,
            cloneReady: isSeedReady(currentClone.dir),
          });
        } catch (error) {
          process.send({ type: "error", pid: process.pid, message: error?.stack || String(error) });
        }
      });
      process.send({ type: "ready", pid: process.pid });
    `;

    const workerCount = 6;
    const workers = [];
    const stderrByPid = new Map();
    t.after(async () => {
      for (const worker of workers) {
        if (worker.exitCode === null && worker.signalCode === null) {
          try {
            worker.send({ type: "stop" });
          } catch {
            worker.kill("SIGKILL");
          }
        }
      }
      await Promise.all(
        workers.map((worker) =>
          worker.exitCode !== null || worker.signalCode !== null ? Promise.resolve() : once(worker, "exit")
        )
      );
    });

    for (let i = 0; i < workerCount; i++) {
      const worker = spawn(process.execPath, ["--input-type=module", "-e", workerScript], {
        stdio: ["ignore", "ignore", "pipe", "ipc"],
      });
      stderrByPid.set(worker.pid, "");
      worker.stderr.on("data", (chunk) => {
        stderrByPid.set(worker.pid, stderrByPid.get(worker.pid) + chunk);
      });
      workers.push(worker);
    }
    await Promise.all(workers.map((worker) => nextMessage(worker)));

    const deadPid = await getDeadPid();
    const scenarios = [
      {
        name: "stale lock file (pid 0)",
        plant(lockPath) {
          writeFileSync(
            lockPath,
            JSON.stringify({ token: "stale-0", hostname: hostname(), pid: 0, startedAt: Date.now() - 60_000 })
          );
        },
      },
      {
        name: "stale lock file (exited process pid)",
        plant(lockPath) {
          writeFileSync(
            lockPath,
            JSON.stringify({ token: "stale-dead", hostname: hostname(), pid: deadPid, startedAt: Date.now() - 60_000 })
          );
        },
      },
      {
        name: "legacy stale lock directory",
        plant(lockPath) {
          mkdirSync(lockPath, { recursive: true });
          writeFileSync(path.join(lockPath, ".owner.json"), JSON.stringify({ hostname: hostname(), pid: deadPid }));
        },
      },
      {
        name: "stale lock file + stale reclaim guard",
        plant(lockPath) {
          writeFileSync(
            lockPath,
            JSON.stringify({ token: "stale-main", hostname: hostname(), pid: deadPid, startedAt: Date.now() - 60_000 })
          );
          writeFileSync(
            `${lockPath}.reclaim`,
            JSON.stringify({ token: "stale-guard", hostname: hostname(), pid: deadPid, startedAt: Date.now() - 60_000 })
          );
        },
      },
    ];

    for (const [roundIndex, scenario] of scenarios.entries()) {
      const privateSeed = path.join(
        nextRoot,
        "node_modules",
        `.vite-test-race-seed-${process.pid}-${Date.now()}-${roundIndex}`
      );
      const lockPath = `${privateSeed}.lock`;
      t.after(() => {
        rmSync(privateSeed, { recursive: true, force: true });
        rmSync(lockPath, { recursive: true, force: true });
        rmSync(`${lockPath}.reclaim`, { recursive: true, force: true });
      });
      scenario.plant(lockPath);

      const repliesPromise = Promise.all(workers.map((worker) => nextMessage(worker)));
      for (const worker of workers) {
        worker.send({ type: "run", seedDir: privateSeed });
      }
      const replies = await repliesPromise;

      try {
        for (const reply of replies) {
          assert.equal(
            reply.type,
            "done",
            `[${scenario.name}] Worker ${reply.pid} failed: ${reply.message || stderrByPid.get(reply.pid)}`
          );
          assert.equal(reply.cloneReady, true, `[${scenario.name}] Clone must be ready`);
          assert.equal(existsSync(reply.runDir), true, `[${scenario.name}] Live clone dir must exist`);
          const runOwner = JSON.parse(readFileSync(path.join(reply.runDir, ".owner.json"), "utf8"));
          assert.equal(runOwner.pid, reply.pid);
          assert.equal(typeof runOwner.token, "string");
          assert.equal(typeof runOwner.startedAt, "number");
        }
        const warmers = replies.filter((reply) => reply.warmed);
        assert.equal(
          warmers.length,
          1,
          `[${scenario.name}] Expected exactly 1 warmer across ${workerCount} racing processes, got ${warmers.length}`
        );
        assert.equal(
          warmers[0].lockIntact,
          true,
          `[${scenario.name}] Another process deleted or replaced the live seed lock while warming`
        );
        assert.equal(new Set(replies.map((reply) => reply.runDir)).size, workerCount);
        assert.equal(isSeedReady(privateSeed), true);
        assert.equal(existsSync(lockPath), false, `[${scenario.name}] Seed lock must be released`);
        assert.equal(existsSync(`${lockPath}.reclaim`), false, `[${scenario.name}] Reclaim guard must be released`);
      } finally {
        const cleanedPromise = Promise.all(workers.map((worker) => nextMessage(worker)));
        for (const worker of workers) worker.send({ type: "cleanup" });
        await cleanedPromise;
      }
    }
  }
);

test(
  "withSeedLock only releases a lock it owns and concurrent pruneStaleEntries preserves live run dirs (#2156)",
  { timeout: 30_000 },
  async (t) => {
    const stamp = `${process.pid}-${Date.now()}`;
    const lockPath = path.join(nextRoot, "node_modules", `.vite-test-own-lock-${stamp}.lock`);
    t.after(() => {
      rmSync(lockPath, { recursive: true, force: true });
      rmSync(`${lockPath}.reclaim`, { recursive: true, force: true });
    });

    const otherOwner = {
      token: `other-owner-${stamp}`,
      hostname: hostname(),
      pid: process.pid,
      startedAt: Date.now(),
    };
    await withSeedLock(lockPath, t.signal, async ({ owner, verifyOwnership }) => {
      assert.equal(verifyOwnership(), true);
      assert.equal(owner.pid, process.pid);
      assert.equal(typeof owner.token, "string");
      assert.equal(typeof owner.startedAt, "number");
      // Simulate another owner taking over the lock path before release.
      writeFileSync(lockPath, JSON.stringify(otherOwner));
      assert.equal(verifyOwnership(), false);
    });
    assert.equal(existsSync(lockPath), true, "withSeedLock must not delete a lock owned by another token");
    assert.deepEqual(JSON.parse(readFileSync(lockPath, "utf8")), otherOwner);

    // Prepare a tiny ready seed so a separate child process can hold a live .vite-test-run-<tag>-* dir.
    const miniSeed = path.join(nextRoot, "node_modules", `.vite-test-prune-seed-${stamp}`);
    mkdirSync(path.join(miniSeed, "deps"), { recursive: true });
    writeFileSync(path.join(miniSeed, "deps", "_metadata.json"), "{}");
    writeFileSync(path.join(miniSeed, "_svelte_metadata.json"), "{}");

    const tag = rootCacheTag(nextRoot);
    const deadRunDir = path.join(nextRoot, "node_modules", `.vite-test-run-${tag}-dead-${stamp}`);
    const freshUnownedRunDir = path.join(nextRoot, "node_modules", `.vite-test-run-${tag}-fresh-${stamp}`);
    mkdirSync(path.join(deadRunDir, "deps"), { recursive: true });
    writeFileSync(path.join(deadRunDir, "deps", "_metadata.json"), "{}");
    writeFileSync(
      path.join(deadRunDir, ".owner.json"),
      JSON.stringify({ token: "dead-run", hostname: hostname(), pid: 0, startedAt: Date.now() - 60_000 })
    );
    mkdirSync(freshUnownedRunDir, { recursive: true });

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
      rmSync(miniSeed, { recursive: true, force: true });
      rmSync(deadRunDir, { recursive: true, force: true });
      rmSync(freshUnownedRunDir, { recursive: true, force: true });
    });
    const holderMsg = await nextMessage(holder);
    assert.equal(holderMsg.type, "ready");
    const liveRunDir = holderMsg.runDir;
    assert.equal(existsSync(liveRunDir), true);

    const currentSeed = cacheSeedPath(nextRoot);
    const pruners = Array.from({ length: 4 }, () =>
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
    const prunerResults = await Promise.all(
      pruners.map(async (child) => {
        let stderr = "";
        child.stderr.on("data", (chunk) => {
          stderr += chunk;
        });
        const [code, signal] = await once(child, "exit");
        return { code, signal, stderr };
      })
    );
    for (const result of prunerResults) {
      assert.equal(result.signal, null, result.stderr);
      assert.equal(result.code, 0, result.stderr);
    }
    assert.equal(existsSync(liveRunDir), true, "pruneStaleEntries must never delete a live process's runDir");
    assert.equal(
      existsSync(freshUnownedRunDir),
      true,
      "pruneStaleEntries must not delete a newly created runDir before its owner grace period expires"
    );
    assert.equal(existsSync(deadRunDir), false, "pruneStaleEntries must remove a dead process's stale runDir");

    holder.send({ type: "stop" });
    await holderExit;
    assert.equal(existsSync(liveRunDir), false, "Live process must clean up its own runDir on exit");
  }
);
