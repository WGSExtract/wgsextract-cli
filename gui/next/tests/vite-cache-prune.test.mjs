import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { hostname } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { cacheSeedPath, rootCacheTag, SEED_READY_FILE } from "./vite-cache.mjs";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));
const cacheHelper = new URL("./vite-cache.mjs", import.meta.url).href;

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

function cleanupMatchingEntries(dir, prefix) {
  try {
    for (const name of readdirSync(dir)) {
      if (name.startsWith(prefix)) rmSync(path.join(dir, name), { recursive: true, force: true });
    }
  } catch {
    // Ignore cleanup errors.
  }
}

async function runPruners(currentSeed, count = 1) {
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
    const ancientTime = new Date(Date.now() - 25 * 60 * 60 * 1000);

    // Prepare a tiny ready seed so a separate child process can hold a live .vite-test-run-<tag>-* dir.
    const miniSeed = path.join(nodeModules, `.vite-test-prune-seed-${stamp}`);
    mkdirSync(path.join(miniSeed, "deps"), { recursive: true });
    writeFileSync(path.join(miniSeed, "deps", "_metadata.json"), "{}");
    writeFileSync(path.join(miniSeed, "_svelte_metadata.json"), "{}");
    writeFileSync(path.join(miniSeed, SEED_READY_FILE), JSON.stringify({ version: "v2", pid: process.pid }));

    const fixtureSpecs = [
      {
        name: `.vite-test-run-${tag}-dead-stale-${stamp}`,
        owner: { token: "dead-stale", hostname: hostname(), pid: deadPid, startedAt: pastRunTime.getTime() },
        mtime: pastRunTime,
        expected: false,
        reason: "must remove a dead process's stale runDir",
      },
      {
        name: `.vite-test-run-${tag}-dead-young-${stamp}`,
        owner: { token: "dead-young", hostname: hostname(), pid: deadPid, startedAt: Date.now() },
        expected: true,
        reason: "must not delete a runDir younger than threshold",
      },
      {
        name: `.vite-test-run-${tag}-unowned-recent-${stamp}`,
        mtime: pastRunTime,
        expected: true,
        reason: "must not delete an unowned runDir younger than 24 h",
      },
      {
        name: `.vite-test-run-${tag}-unowned-ancient-${stamp}`,
        mtime: ancientTime,
        expected: false,
        reason: "must remove an unowned runDir older than 24 h",
      },
      {
        name: `.vite-test-run-${tag}-other-host-${stamp}`,
        owner: { token: "other-host", hostname: "other-host.invalid", pid: deadPid, startedAt: pastRunTime.getTime() },
        mtime: pastRunTime,
        expected: true,
        reason: "must not delete another host's runDir",
      },
      {
        name: `.vite-test-seed-${tag}-dead-${stamp}.tmp-${deadPid}-dead`,
        owner: { token: "dead-staging", hostname: hostname(), pid: deadPid, startedAt: Date.now() },
        expected: false,
        reason: "must remove a dead same-host staging dir regardless of age",
      },
      {
        name: `.vite-test-seed-${tag}-other-${stamp}.tmp-${deadPid}-other`,
        owner: {
          token: "other-host-staging",
          hostname: "other-host.invalid",
          pid: deadPid,
          startedAt: ancientTime.getTime(),
        },
        mtime: ancientTime,
        expected: true,
        reason: "must not delete another host's staging dir regardless of age",
      },
      {
        name: `.vite-test-seed-${tag}-unowned-recent-${stamp}.tmp-2-new`,
        mtime: pastSeedTime,
        expected: true,
        reason: "must not delete an unowned staging dir younger than 24 h",
      },
      {
        name: `.vite-test-seed-${tag}-unowned-old-${stamp}.tmp-1-old`,
        mtime: ancientTime,
        expected: false,
        reason: "must remove an unowned staging dir older than 24 h",
      },
      {
        name: `.vite-test-seed-${tag}-oldpublished-${stamp}`,
        mtime: pastSeedTime,
        expected: false,
        reason: "must remove a stale published seed dir",
      },
      {
        name: `.vite-test-seed-${tag}-newpublished-${stamp}`,
        expected: true,
        reason: "must not delete a fresh published seed",
      },
    ];
    const fixtures = fixtureSpecs.map((spec) => {
      const dir = path.join(nodeModules, spec.name);
      mkdirSync(path.join(dir, "deps"), { recursive: true });
      if (spec.owner) writeFileSync(path.join(dir, ".owner.json"), JSON.stringify(spec.owner));
      if (spec.mtime) utimesSync(dir, spec.mtime, spec.mtime);
      return { ...spec, dir };
    });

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
      for (const dir of [miniSeed, ...fixtures.map((f) => f.dir)]) {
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
    await runPruners(currentSeed, 4);

    assert.equal(existsSync(liveRunDir), true, "pruneStaleEntries must never delete a live process's runDir");
    for (const fixture of fixtures) {
      assert.equal(existsSync(fixture.dir), fixture.expected, `pruneStaleEntries ${fixture.reason}`);
    }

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

    await runPruners(currentSeed);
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

    await runPruners(currentSeed);
    assert.equal(
      existsSync(liveStagingDir),
      false,
      "pruneStaleEntries must remove the staging dir once its owning warmer has exited"
    );
  }
);
