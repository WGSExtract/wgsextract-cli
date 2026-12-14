import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFileSync, rmSync, statSync } from "node:fs";
import { createServer as createHttpServer } from "node:http";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { instrumentPage } from "./browser.mjs";
import { describePreviewForUrl, startPreview } from "./preview.mjs";
import { preparePreviewCache } from "./vite-cache.mjs";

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

test("exit hooks stop child previews before removing Vite cache run dirs (#2156)", () => {
  const names = process.listeners("exit").map((fn) => fn.name);
  const stopIndex = names.indexOf("stopLivePreviewsOnExit");
  const cleanupIndex = names.indexOf("cleanupActiveCachesOnExit");
  assert.ok(stopIndex >= 0, `Expected stopLivePreviewsOnExit listener in ${JSON.stringify(names)}`);
  assert.ok(cleanupIndex >= 0, `Expected cleanupActiveCachesOnExit listener in ${JSON.stringify(names)}`);
  assert.ok(
    stopIndex < cleanupIndex,
    `Expected stopLivePreviewsOnExit (${stopIndex}) before cleanupActiveCachesOnExit (${cleanupIndex})`
  );
});

test(
  "concurrent previews isolate their Vite caches and serve optimized Svelte modules without 504s (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const [urlA, urlB] = await Promise.all([
      startPreview(t, ["--mock-speed", "10"], {}, { dev: true }),
      startPreview(t, ["--mock-speed", "10"], {}, { dev: true }),
    ]);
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
  "preview reuses the warmed Vite seed without re-optimizing dependencies (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const nodeModules = path.join(nextRoot, "node_modules");
    const seedName = `.vite-test-reuse-seed-${process.pid}-${Date.now()}`;
    const seedDir = path.join(nodeModules, seedName);
    t.after(() => {
      rmSync(seedDir, { recursive: true, force: true });
    });

    const clone = await preparePreviewCache(nextRoot, t.signal, { seedDir });
    t.after(() => clone.cleanup());

    const seedMetaPath = path.join(seedDir, "deps", "_metadata.json");
    const seedSveltePath = path.join(seedDir, "_svelte_metadata.json");
    const runMetaPath = path.join(clone.dir, "deps", "_metadata.json");
    const runSveltePath = path.join(clone.dir, "_svelte_metadata.json");
    const seedIno = statSync(seedMetaPath).ino;
    const seedSvelteIno = statSync(seedSveltePath).ino;
    const preStartRunMetaIno = statSync(runMetaPath).ino;
    if (!clone.usedCopyFallback) {
      assert.equal(preStartRunMetaIno, seedIno, "Hardlinked clone deps/_metadata.json must share the seed inode");
    }
    const seedMeta = JSON.parse(readFileSync(seedMetaPath, "utf8"));
    const seedSvelte = JSON.parse(readFileSync(seedSveltePath, "utf8"));

    const baseUrl = await startPreview(t, ["--cache-dir", clone.dir, "--mock-speed", "10"]);
    const getLogs = async () => (await describePreviewForUrl(baseUrl, { waitMs: 0 })) ?? "";

    const mainRes = await fetch(`${baseUrl}/next/src/main.ts`);
    assert.equal(mainRes.status, 200, await getLogs());
    const mainCode = await mainRes.text();
    const match = mainCode.match(/["'](\/next\/node_modules\/\.vite-test-run-[^"']+\/deps\/svelte\.js[^"']*)["']/);
    assert.ok(match, `Expected isolated Vite cacheDir URL in main.ts:\n${mainCode.slice(0, 400)}`);
    const depRes = await fetch(`${baseUrl}${match[1]}`);
    assert.equal(depRes.status, 200, await getLogs());

    const runMeta = JSON.parse(readFileSync(runMetaPath, "utf8"));
    const runSvelte = JSON.parse(readFileSync(runSveltePath, "utf8"));
    const logs = await getLogs();

    assert.equal(
      statSync(runMetaPath).ino,
      preStartRunMetaIno,
      `Preview replaced deps/_metadata.json instead of reusing the cloned seed:\n${logs}`
    );
    assert.notEqual(
      statSync(runSveltePath).ino,
      seedSvelteIno,
      "_svelte_metadata.json must remain a separate copy, not a hardlink to the seed"
    );
    assert.equal(runMeta.configHash, seedMeta.configHash);
    assert.equal(runMeta.lockfileHash, seedMeta.lockfileHash);
    assert.equal(runMeta.hash, seedMeta.hash);
    assert.deepEqual(runSvelte, seedSvelte);
    assert.equal(logs.includes("Forced re-optimization"), false, `Unexpected forced re-optimization:\n${logs}`);
    assert.equal(logs.includes("Re-optimizing dependencies"), false, `Unexpected dependency re-optimization:\n${logs}`);
  }
);

test(
  "ERR_CONNECTION_REFUSED on page.goto logs preview stderr and exit status (#2344)",
  { timeout: 30_000 },
  async (t) => {
    const controller = new AbortController();
    const hooks = [];
    const logged = [];
    t.mock.method(console, "error", (...args) => {
      logged.push(args.join(" "));
    });
    try {
      const url = await startPreview({ signal: controller.signal, after: (hook) => hooks.push(hook) });
      controller.abort();
      assert.equal(await stopsAnswering(url), true);

      const page = instrumentPage({
        url: () => `${url}/next/jobs`,
        async goto(target) {
          throw new Error(`page.goto: net::ERR_CONNECTION_REFUSED at ${target}`);
        },
        async reload() {
          throw new Error("page.reload: net::ERR_CONNECTION_REFUSED");
        },
      });
      await assert.rejects(
        () => page.goto(`${url}/next/jobs`),
        (error) => {
          assert.match(error.message, /ERR_CONNECTION_REFUSED/);
          assert.match(error.message, /Preview server diagnostics for http:\/\/127\.0\.0\.1:\d+/);
          assert.match(error.message, /exited \(code=(?:\d+|null), signal=(?:null|\w+)\)/);
          assert.match(error.message, /stderr:/);
          return true;
        }
      );
      assert.equal(logged.length, 1);
      assert.match(logged[0], /exited \(code=(?:\d+|null), signal=(?:null|\w+)\)/);
      assert.match(logged[0], /stderr:/);

      // Non-connection-refused failures do not emit preview server diagnostics.
      const otherPage = instrumentPage(
        {
          url: () => `${url}/next/jobs`,
          async goto() {
            throw new Error("page.goto: Timeout 30000ms exceeded");
          },
          async reload() {},
        },
        async () => {
          throw new Error("describePreview should not be called for non-connection-refused errors");
        }
      );
      await assert.rejects(() => otherPage.goto(`${url}/next/jobs`), /Timeout 30000ms exceeded/);
      assert.equal(logged.length, 1);
    } finally {
      controller.abort();
      await Promise.all(hooks.map((hook) => hook()));
    }
    assert.equal(await describePreviewForUrl("http://127.0.0.1:1"), null);
  }
);

test("instrumentPage is idempotent and logs diagnostics once per refused navigation (#2344)", async (t) => {
  const logged = [];
  t.mock.method(console, "error", (...args) => {
    logged.push(args.join(" "));
  });
  const diagnostics =
    "Preview server diagnostics for http://127.0.0.1:43210: exited (code=1, signal=null)\nstderr:\nboom";
  let describeCalls = 0;
  const describePreview = async () => {
    describeCalls += 1;
    return diagnostics;
  };
  const page = {
    url: () => "http://127.0.0.1:43210/next/jobs",
    async goto(target) {
      throw new Error(`page.goto: net::ERR_CONNECTION_REFUSED at ${target}`);
    },
    async reload() {
      throw new Error("page.reload: net::ERR_CONNECTION_REFUSED");
    },
  };

  assert.equal(instrumentPage(page, describePreview), page);
  assert.equal(instrumentPage(page, describePreview), page);

  await assert.rejects(
    () => page.goto("http://127.0.0.1:43210/next/jobs"),
    (error) => {
      assert.equal(error.message.split(diagnostics).length - 1, 1);
      return true;
    }
  );
  assert.equal(describeCalls, 1);
  assert.equal(logged.length, 1);
  assert.equal(logged[0], diagnostics);

  await assert.rejects(
    () => page.reload(),
    (error) => {
      assert.equal(error.message.split(diagnostics).length - 1, 1);
      return true;
    }
  );
  assert.equal(describeCalls, 2);
  assert.equal(logged.length, 2);
  assert.equal(logged[1], diagnostics);
});

test(
  "startPreview retries on port collision and ignores an imposter answering /v1/library (#2344)",
  { timeout: 30_000 },
  async (t) => {
    let imposterHits = 0;
    const imposter = createHttpServer((request, response) => {
      imposterHits += 1;
      response
        .writeHead(200, { "Content-Type": "application/json" })
        .end(JSON.stringify({ people: [], unassigned: [] }));
    });
    imposter.listen(0, "127.0.0.1");
    await once(imposter, "listening");
    t.after(
      () =>
        new Promise((resolve) => {
          imposter.closeAllConnections?.();
          imposter.close(resolve);
        })
    );
    const occupiedPort = imposter.address().port;
    const chosenAttempts = [];

    const url = await startPreview(
      t,
      ["--mock-speed", "10"],
      {},
      {
        pickPort: async (attempt) => {
          chosenAttempts.push(attempt);
          return attempt === 0 ? occupiedPort : 0;
        },
      }
    );

    assert.deepEqual(chosenAttempts, [0, 1]);
    assert.notEqual(url, `http://127.0.0.1:${occupiedPort}`);
    assert.equal(imposterHits, 0, "startPreview must not poll a collided port before dev.mjs confirms it is listening");
    const response = await fetch(`${url}/v1/library`);
    assert.equal(response.status, 200);
    const mainResponse = await fetch(`${url}/next/`);
    assert.equal(mainResponse.status, 200);
  }
);

test(
  "startPreview fails fast with server stderr when port retries exhaust or startup fails (#2344)",
  { timeout: 30_000 },
  async (t) => {
    const blocker = createHttpServer((_request, response) => {
      response.writeHead(200).end("ok");
    });
    blocker.listen(0, "127.0.0.1");
    await once(blocker, "listening");
    t.after(
      () =>
        new Promise((resolve) => {
          blocker.closeAllConnections?.();
          blocker.close(resolve);
        })
    );
    const occupiedPort = blocker.address().port;
    const exhaustedAttempts = [];

    await assert.rejects(
      startPreview(
        t,
        ["--mock-speed", "10"],
        {},
        {
          startRetries: 2,
          pickPort: async (attempt) => {
            exhaustedAttempts.push(attempt);
            return occupiedPort;
          },
        }
      ),
      new RegExp(`Port ${occupiedPort} is already in use`)
    );
    assert.deepEqual(exhaustedAttempts, [0, 1]);

    const nonCollisionAttempts = [];
    await assert.rejects(
      startPreview(
        t,
        ["--mock-guided", "--api", "real"],
        {},
        {
          startRetries: 5,
          pickPort: async (attempt) => {
            nonCollisionAttempts.push(attempt);
            return 0;
          },
        }
      ),
      /requires a loopback mock preview/
    );
    assert.deepEqual(nonCollisionAttempts, [0]);
  }
);

test(
  "bundled mock previews reuse across tests and reset mock state between tests (#2297)",
  { timeout: 45_000 },
  async (t) => {
    let firstUrl;
    let initialJobCount;
    await t.test("first test mutates mock jobs", async (sub) => {
      firstUrl = await startPreview(sub, ["--mock-speed", "10", "--mock-tool-jobs"]);
      const indexRes = await fetch(`${firstUrl}/next/`);
      assert.equal(indexRes.status, 200);
      const html = await indexRes.text();
      assert.match(html, /__WGSE_PREVIEW_FLAGS__=\{"libraryEdits":false,"realPreview":false,"mockGuided":false\}/);

      const beforeJobs = await (await fetch(`${firstUrl}/v1/jobs`)).json();
      initialJobCount = beforeJobs.jobs.length;
      const submitRes = await fetch(`${firstUrl}/v1/ops/info/coverage-sample`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ input: "/demo/alex.cram" }),
      });
      assert.ok(submitRes.status >= 200 && submitRes.status < 300, `Unexpected submit status ${submitRes.status}`);
      const afterJobs = await (await fetch(`${firstUrl}/v1/jobs`)).json();
      assert.equal(afterJobs.jobs.length, initialJobCount + 1);
    });

    await t.test("second test reuses the preview with reset mock state", async (sub) => {
      const secondUrl = await startPreview(sub, ["--mock-speed", "10", "--mock-tool-jobs"]);
      assert.equal(secondUrl, firstUrl, "Sequential tests with identical mock args should reuse the preview");
      const resetJobs = await (await fetch(`${secondUrl}/v1/jobs`)).json();
      assert.equal(resetJobs.jobs.length, initialJobCount, "Mock server state must reset between reused tests");
    });

    await t.test("distinct preview flags get distinct injected flags", async (sub) => {
      const guidedUrl = await startPreview(sub, ["--mock-guided"]);
      assert.notEqual(guidedUrl, firstUrl);
      const html = await (await fetch(`${guidedUrl}/next/`)).text();
      assert.match(html, /__WGSE_PREVIEW_FLAGS__=\{"libraryEdits":false,"realPreview":false,"mockGuided":true\}/);
    });
  }
);
