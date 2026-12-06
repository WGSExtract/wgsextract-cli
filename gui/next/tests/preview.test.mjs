import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync, mkdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { hostname } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { startPreview } from "./preview.mjs";
import { isSeedReady, preparePreviewCache } from "./vite-cache.mjs";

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
    });
    // Simulate a stale lock left behind by a dead process on this host.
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
