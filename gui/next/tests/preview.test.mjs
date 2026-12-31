import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { EventEmitter, once } from "node:events";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { Agent as HttpAgent, createServer as createHttpServer, request as httpRequest } from "node:http";
import os from "node:os";
import path from "node:path";
import test, { before } from "node:test";
import { fileURLToPath } from "node:url";
import { createHostAllowlist } from "../scripts/allowed-hosts.mjs";
import { createScopedBrowserHandle, instrumentPage } from "./browser.mjs";
import { preparePreviewBundle, previewBundlePath, pruneStaleBundleDirs } from "./preview-bundle.mjs";
import { describePreviewForUrl, startPreview } from "./preview.mjs";
import { preparePreviewCache, rootCacheTag, writeOwnerJsonAtomic } from "./vite-cache.mjs";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));

before(
  async (t) => {
    await preparePreviewBundle(nextRoot, t.signal);
  },
  { timeout: 120_000 }
);

async function stopsAnswering(url) {
  for (let attempt = 0; attempt < 400; attempt++) {
    if (!(await fetch(`${url}/v1/library`).catch(() => null))) return true;
    await new Promise((resolve) => setTimeout(resolve, 25));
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
      for (const attempts of [1, 5]) {
        const before = nonOkStatuses.length;
        await assert.rejects(
          startPreview(caller(), ["--mock-speed", "10"], { authorization: "Bearer deny" }, { attempts }),
          /Preview did not start:/
        );
        assert.equal(nonOkStatuses.length - before, attempts, "Each readiness attempt must observe the denied response");
        assert.equal(await nativeFetch(\`\${previewUrl}/v1/library\`).catch(() => null), null);
      }
    } finally {
      globalThis.fetch = nativeFetch;
    }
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
  "preview reuses the warmed Vite seed without re-optimizing dependencies (#2156)",
  { timeout: 60_000 },
  async (t) => {
    const { cacheSeedPath } = await import("./vite-cache.mjs");
    const seedDir = cacheSeedPath(nextRoot);

    const clone = await preparePreviewCache(nextRoot, t.signal);
    t.after(() => clone.cleanup());

    const seedMetaPath = path.join(seedDir, "deps", "_metadata.json");
    const seedSveltePath = path.join(seedDir, "_svelte_metadata.json");
    const runMetaPath = path.join(clone.dir, "deps", "_metadata.json");
    const runSveltePath = path.join(clone.dir, "_svelte_metadata.json");
    const seedIno = statSync(seedMetaPath, { bigint: true }).ino;
    const seedSvelteIno = statSync(seedSveltePath, { bigint: true }).ino;
    const preStartRunMetaIno = statSync(runMetaPath, { bigint: true }).ino;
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
      statSync(runMetaPath, { bigint: true }).ino,
      preStartRunMetaIno,
      `Preview replaced deps/_metadata.json instead of reusing the cloned seed:\n${logs}`
    );
    assert.notEqual(
      statSync(runSveltePath, { bigint: true }).ino,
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
      const submitRes = await fetch(`${firstUrl}/v1/ops/qc/coverage`, {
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

test(
  "bundled preview enforces allowedHosts before serving static assets or proxying real API (#2297)",
  { timeout: 30_000 },
  async (t) => {
    const temp = mkdtempSync(path.join(os.tmpdir(), "wgse-preview-hosts-"));
    t.after(() => rmSync(temp, { recursive: true, force: true }));
    let libraryHits = 0;
    const token = "fixture-real-token";
    const upstream = createHttpServer((request, response) => {
      if (request.headers.authorization !== `Bearer ${token}`) {
        response.writeHead(401).end();
        return;
      }
      if (request.url === "/v1/") {
        response
          .writeHead(200, { "Content-Type": "application/json" })
          .end(JSON.stringify({ name: "wgsextract", version: "0.0.0-test" }));
        return;
      }
      if (request.url === "/v1/library") {
        libraryHits += 1;
        response
          .writeHead(200, { "Content-Type": "application/json" })
          .end(JSON.stringify({ people: [], unassigned: [] }));
        return;
      }
      response.writeHead(404).end();
    });
    upstream.listen(0, "127.0.0.1");
    await once(upstream, "listening");
    t.after(
      () =>
        new Promise((resolve) => {
          upstream.closeAllConnections?.();
          upstream.close(resolve);
        })
    );
    const discoveryPath = path.join(temp, "server.json");
    writeFileSync(
      discoveryPath,
      JSON.stringify({
        url: `http://127.0.0.1:${upstream.address().port}/v1`,
        token,
        pid: process.pid,
      }),
      { mode: 0o600 }
    );
    const previewUrl = await startPreview(t, [
      "--api",
      "real",
      "--server-json",
      discoveryPath,
      "--allowed-host",
      "review.example",
    ]);
    const port = Number(new URL(previewUrl).port);
    const rawGet = (reqPath, host) =>
      new Promise((resolve, reject) => {
        const req = httpRequest(
          { hostname: "127.0.0.1", port, path: reqPath, method: "GET", headers: { host } },
          (res) => {
            res.resume();
            res.once("end", () => resolve(res.statusCode));
          }
        );
        req.once("error", reject);
        req.end();
      });

    const hitsAfterReady = libraryHits;
    assert.equal(await rawGet("/next/", `evil.example:${port}`), 403);
    assert.equal(await rawGet("/v1/library", `evil.example:${port}`), 403);
    assert.equal(libraryHits, hitsAfterReady, "Disallowed Host must be rejected before contacting real upstream");
    assert.equal(await rawGet("/next/", `review.example:${port}`), 200);
    assert.equal(await rawGet("/v1/library", `review.example:${port}`), 200);
    assert.equal(libraryHits, hitsAfterReady + 1);
  }
);

test(
  "dev.mjs --build-test-bundle refuses a non-empty --bundle-dir without wiping existing files (#2297)",
  { timeout: 30_000 },
  async (t) => {
    const temp = mkdtempSync(path.join(os.tmpdir(), "wgse-nonempty-bundle-"));
    t.after(() => rmSync(temp, { recursive: true, force: true }));
    const sentinel = path.join(temp, "keep.txt");
    writeFileSync(sentinel, "preserve-me", "utf8");

    const child = spawn(process.execPath, ["scripts/dev.mjs", "--build-test-bundle", "--bundle-dir", temp], {
      cwd: nextRoot,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stderr = "";
    child.stderr.on("data", (chunk) => {
      stderr += String(chunk);
    });
    const [code] = await once(child, "exit");
    assert.notEqual(code, 0, "Expected non-zero exit for non-empty --bundle-dir");
    assert.match(stderr, /must be nonexistent or empty/);
    assert.equal(readFileSync(sentinel, "utf8"), "preserve-me");
  }
);

test(
  "abort stops the preview immediately while keeping #2344 diagnostics until final cleanup (#2297)",
  { timeout: 30_000 },
  async () => {
    const controller = new AbortController();
    const hooks = [];
    let url;
    try {
      url = await startPreview({ signal: controller.signal, after: (hook) => hooks.push(hook) });
      controller.abort();
      assert.equal(await stopsAnswering(url), true);
      // Even after the preview has fully exited, diagnostics must remain available until t.after runs.
      const diagnostics = await describePreviewForUrl(url, { waitMs: 3_000 });
      assert.ok(diagnostics, "Expected diagnostics to remain available after abort until teardown");
      assert.match(diagnostics, /exited \(code=(?:\d+|null), signal=(?:null|\w+)\)/);
      assert.match(diagnostics, /stoppedByHarness=false/);
    } finally {
      controller.abort();
      await Promise.all(hooks.map((hook) => hook()));
    }
    assert.equal(await describePreviewForUrl(url, { waitMs: 0 }), null);
  }
);

test(
  "mock preview reset cancels pending ?wait= polls and aborts open SSE streams cleanly (#2297)",
  { timeout: 30_000 },
  async (t) => {
    let previewUrl;
    let waitOutcome;
    let sseOutcome;
    let initialJobCount;

    await t.test("first test leaves an open ?wait= poll and an open SSE stream", async (sub) => {
      previewUrl = await startPreview(sub, ["--mock-speed", "1", "--mock-tool-jobs"]);
      const beforeJobs = await (await fetch(`${previewUrl}/v1/jobs`)).json();
      initialJobCount = beforeJobs.jobs.length;
      const submitRes = await fetch(`${previewUrl}/v1/ops/qc/coverage`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ input: "/demo/alex.cram" }),
      });
      assert.ok(submitRes.status >= 200 && submitRes.status < 300);
      const created = await submitRes.json();
      const jobId = created.id;
      assert.ok(jobId);

      // Start a long blocking ?wait=60 poll that would otherwise sit for 60s.
      waitOutcome = fetch(`${previewUrl}/v1/jobs/${jobId}?wait=60`)
        .then(async (res) => {
          await res.text().catch(() => "");
          return "ended";
        })
        .catch(() => "aborted");

      // Open an unfinished SSE stream and wait until its initial event arrives.
      const sseRes = await fetch(`${previewUrl}/v1/jobs/${jobId}/events`);
      assert.equal(sseRes.status, 200);
      const reader = sseRes.body.getReader();
      const firstChunk = await reader.read();
      assert.equal(firstChunk.done, false, "Expected initial SSE event");
      sseOutcome = (async () => {
        try {
          while (true) {
            const next = await reader.read();
            if (next.done) return "ended";
          }
        } catch {
          return "aborted";
        }
      })();
    });

    await t.test("second test resets and reuses the preview without hanging open requests", async (sub) => {
      const reusedUrl = await startPreview(sub, ["--mock-speed", "1", "--mock-tool-jobs"]);
      assert.equal(reusedUrl, previewUrl);
      let timer;
      let settled;
      try {
        settled = await Promise.race([
          Promise.all([waitOutcome, sseOutcome]),
          new Promise((resolve) => {
            timer = setTimeout(() => resolve("timed-out"), 3_000);
          }),
        ]);
      } finally {
        clearTimeout(timer);
      }
      assert.notEqual(settled, "timed-out", "Pending ?wait= and SSE streams must close promptly on reset");
      const afterResetJobs = await (await fetch(`${reusedUrl}/v1/jobs`)).json();
      assert.equal(afterResetJobs.jobs.length, initialJobCount);
    });
  }
);

test(
  "mock preview reset retires pooled proxy sockets before the next proxied request (#2297)",
  // SIGSTOP/SIGCONT pin the event-loop order; Windows has no job-control signals.
  { timeout: 30_000, skip: process.platform === "win32" && "needs SIGSTOP/SIGCONT" },
  async (t) => {
    const bundleDir = await preparePreviewBundle(nextRoot, t.signal);
    const child = spawn(
      process.execPath,
      ["scripts/dev.mjs", "--bundle-dir", bundleDir, "--mock-speed", "10", "--mock-tool-jobs", "--port", "0"],
      { cwd: nextRoot, env: { ...process.env, WGSE_DEV_BUILD: "0" }, stdio: ["ignore", "ignore", "pipe", "ipc"] }
    );
    const exited = once(child, "exit");
    let stderr = "";
    child.stderr.on("data", (chunk) => {
      stderr += String(chunk);
    });
    const clientAgent = new HttpAgent({ keepAlive: true, maxSockets: 1 });
    t.after(async () => {
      clientAgent.destroy();
      if (child.exitCode === null && child.signalCode === null) {
        child.kill("SIGCONT");
        child.kill("SIGKILL");
        await exited;
      }
    });
    const nextMessage = (type, id) =>
      new Promise((resolve, reject) => {
        const onMessage = (message) => {
          if (message?.type !== type || (id !== undefined && message.id !== id)) return;
          child.off("message", onMessage);
          child.off("exit", onExit);
          resolve(message);
        };
        const onExit = (code, signal) => reject(new Error(`dev.mjs exited (${code ?? signal}):\n${stderr}`));
        child.on("message", onMessage);
        child.once("exit", onExit);
      });
    const { port } = await nextMessage("ready");
    const getJobs = (onWritten) =>
      new Promise((resolve, reject) => {
        const req = httpRequest({ host: "127.0.0.1", port, path: "/v1/jobs", agent: clientAgent }, (res) => {
          let body = "";
          res.setEncoding("utf8");
          res.on("data", (chunk) => {
            body += chunk;
          });
          res.on("end", () => resolve({ status: res.statusCode, body }));
        });
        req.once("error", reject);
        if (onWritten) req.once("finish", onWritten);
        req.end();
      });

    for (let id = 1; id <= 3; id++) {
      // Leave a keep-alive proxy socket to the mock server idle in the preview's pool.
      assert.equal((await getJobs()).status, 200);
      // Queue the reset and the next GET while the preview is stopped, so it handles both in one event-loop
      // turn: the reset closes the pooled socket server-side and the GET is proxied before that FIN is read.
      child.kill("SIGSTOP");
      const resetDone = nextMessage("reset-done", id);
      await new Promise((resolve, reject) =>
        child.send({ type: "reset", id }, (error) => (error ? reject(error) : resolve()))
      );
      const afterReset = await getJobs(() => child.kill("SIGCONT"));
      await resetDone;
      assert.equal(afterReset.status, 200, `Proxied GET after reset ${id} must not reuse a closed mock socket`);
      assert.ok(Array.isArray(JSON.parse(afterReset.body).jobs));
    }
  }
);

test(
  "preparePreviewBundle hashes tsconfig/public/patches and rebuilds on in-process input changes (#2297)",
  { timeout: 30_000 },
  async (t) => {
    const temp = mkdtempSync(path.join(os.tmpdir(), "wgse-bundle-stamp-"));
    t.after(() => rmSync(temp, { recursive: true, force: true }));
    const fakeNext = path.join(temp, "next");
    mkdirSync(path.join(fakeNext, "node_modules"), { recursive: true });
    mkdirSync(path.join(fakeNext, "src"), { recursive: true });
    mkdirSync(path.join(fakeNext, "public"), { recursive: true });
    mkdirSync(path.join(fakeNext, "patches"), { recursive: true });
    writeFileSync(path.join(fakeNext, "tsconfig.json"), '{"compilerOptions":{"strict":true}}', "utf8");
    writeFileSync(path.join(fakeNext, "src", "main.ts"), "export const v = 1;\n", "utf8");
    writeFileSync(path.join(fakeNext, "public", "logo.txt"), "v1", "utf8");
    writeFileSync(path.join(fakeNext, "patches", "a.patch"), "p1", "utf8");

    let buildCalls = 0;
    const fakeBuild = async (_root, outDir) => {
      buildCalls += 1;
      mkdirSync(path.join(outDir, "assets"), { recursive: true });
      writeFileSync(path.join(outDir, "index.html"), `<head></head><body>build-${buildCalls}</body>`, "utf8");
    };

    const dir1 = await preparePreviewBundle(fakeNext, t.signal, { buildBundle: fakeBuild });
    assert.equal(buildCalls, 1);
    assert.equal(await preparePreviewBundle(fakeNext, t.signal, { buildBundle: fakeBuild }), dir1);
    assert.equal(buildCalls, 1, "Unchanged inputs should reuse ready bundle");

    writeFileSync(path.join(fakeNext, "tsconfig.json"), '{"compilerOptions":{"strict":false}}', "utf8");
    const dir2 = await preparePreviewBundle(fakeNext, t.signal, { buildBundle: fakeBuild });
    assert.notEqual(dir2, dir1, "Changing tsconfig.json in the same process must produce a new bundle dir");
    assert.equal(buildCalls, 2);

    const beforePublic = previewBundlePath(fakeNext);
    writeFileSync(path.join(fakeNext, "public", "logo.txt"), "v2", "utf8");
    const afterPublic = previewBundlePath(fakeNext);
    assert.notEqual(afterPublic, beforePublic, "Changing public/ must update the bundle stamp");

    writeFileSync(path.join(fakeNext, "patches", "a.patch"), "p2", "utf8");
    assert.notEqual(previewBundlePath(fakeNext), afterPublic, "Changing patches/ must update the bundle stamp");
  }
);

test(
  "pruneStaleBundleDirs preserves aged staging dirs owned by a live PID and removes dead ones (#2297)",
  { timeout: 30_000 },
  async (t) => {
    const temp = mkdtempSync(path.join(os.tmpdir(), "wgse-bundle-prune-"));
    t.after(() => rmSync(temp, { recursive: true, force: true }));
    const fakeNext = path.join(temp, "next");
    const nodeModules = path.join(fakeNext, "node_modules");
    mkdirSync(nodeModules, { recursive: true });

    const sleeper = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" });
    const sleeperClosed = new Promise((resolve) => sleeper.once("close", resolve));
    const sleeperSpawned = once(sleeper, "spawn");
    t.after(async () => {
      if (sleeper.exitCode === null && sleeper.signalCode === null) sleeper.kill("SIGKILL");
      await sleeperClosed;
    });
    await sleeperSpawned;

    const tag = rootCacheTag(fakeNext);
    const currentDir = path.join(nodeModules, `.vite-test-bundle-${tag}-current`);
    const liveStaging = path.join(nodeModules, `.vite-test-bundle-${tag}-other.tmp-${sleeper.pid}-live`);
    const deadStaging = path.join(nodeModules, `.vite-test-bundle-${tag}-other.tmp-999999-dead`);
    mkdirSync(currentDir, { recursive: true });
    mkdirSync(liveStaging, { recursive: true });
    mkdirSync(deadStaging, { recursive: true });

    const oldTime = new Date(Date.now() - 600_000);
    writeOwnerJsonAtomic(liveStaging, {
      token: "live-token",
      hostname: os.hostname(),
      pid: sleeper.pid,
      startedAt: oldTime.getTime(),
    });
    writeOwnerJsonAtomic(deadStaging, {
      token: "dead-token",
      hostname: os.hostname(),
      pid: 999_999,
      startedAt: oldTime.getTime(),
    });
    utimesSync(liveStaging, oldTime, oldTime);
    utimesSync(deadStaging, oldTime, oldTime);

    pruneStaleBundleDirs(fakeNext, currentDir, { force: true });

    assert.equal(statSync(liveStaging).isDirectory(), true, "Live worker staging dir must not be pruned by age");
    assert.throws(() => statSync(deadStaging), /ENOENT/, "Dead worker staging dir should be pruned");
  }
);

test("createHostAllowlist allows explicit non-wildcard --host while rejecting unrelated hosts (#2297)", () => {
  const withExplicitHost = createHostAllowlist({ bindHost: "bind.example", allowedHosts: [".trusted.example"] });
  assert.equal(withExplicitHost("bind.example:5173"), true);
  assert.equal(withExplicitHost("sub.trusted.example:5173"), true);
  assert.equal(withExplicitHost("localhost:5173"), true);
  assert.equal(withExplicitHost("127.0.0.1:5173"), true);
  assert.equal(withExplicitHost("[::1]:5173"), true);
  assert.equal(withExplicitHost("evil.example:5173"), false);
  assert.equal(withExplicitHost(""), false);

  const withWildcardHost = createHostAllowlist({ bindHost: "0.0.0.0", allowedHosts: [] });
  assert.equal(withWildcardHost("0.0.0.0:5173"), true);
  assert.equal(withWildcardHost("evil.example:5173"), false);

  const withIpv6Wildcard = createHostAllowlist({ bindHost: "::", allowedHosts: [] });
  assert.equal(withIpv6Wildcard("evil.example:5173"), false);
});

test(
  "preparePreviewBundle waiter abort rejects promptly without aborting the builder and coalesces retries (#2297)",
  { timeout: 30_000 },
  async (t) => {
    const temp = mkdtempSync(path.join(os.tmpdir(), "wgse-bundle-waiter-"));
    t.after(() => rmSync(temp, { recursive: true, force: true }));
    const fakeNext = path.join(temp, "next");
    mkdirSync(path.join(fakeNext, "node_modules"), { recursive: true });
    mkdirSync(path.join(fakeNext, "src"), { recursive: true });
    writeFileSync(path.join(fakeNext, "src", "main.ts"), "export const x = 1;\n", "utf8");

    let releaseBuild;
    let builderSignalAborted = false;
    let buildStarted;
    const startedPromise = new Promise((resolve) => {
      buildStarted = resolve;
    });
    const slowBuild = async (_root, outDir, buildSignal) => {
      buildStarted();
      await new Promise((resolve) => {
        releaseBuild = resolve;
      });
      builderSignalAborted = Boolean(buildSignal?.aborted);
      mkdirSync(path.join(outDir, "assets"), { recursive: true });
      writeFileSync(path.join(outDir, "index.html"), "<head></head><body>ok</body>", "utf8");
    };

    const builderController = new AbortController();
    const waiterController = new AbortController();
    const builderPromise = preparePreviewBundle(fakeNext, builderController.signal, { buildBundle: slowBuild });
    await startedPromise;
    const waiterPromise = preparePreviewBundle(fakeNext, waiterController.signal, { buildBundle: slowBuild });

    waiterController.abort();
    await assert.rejects(() => waiterPromise, /Preview bundle preparation aborted/);
    releaseBuild();
    const builtDir = await builderPromise;
    assert.equal(builderSignalAborted, false, "Aborting a waiter must not abort the active builder");
    assert.equal(statSync(path.join(builtDir, "index.html")).isFile(), true);

    // Retry coalescing after a failed initial build: two waiters share one replacement build.
    writeFileSync(path.join(fakeNext, "src", "main.ts"), "export const x = 2;\n", "utf8");
    const retryGate = Promise.withResolvers();
    const retryWaiting = Promise.withResolvers();
    t.after(() => retryGate.resolve());
    const retrySignal = globalThis.AbortSignal.any([t.signal]);
    const addAbortListener = retrySignal.addEventListener.bind(retrySignal);
    let registeredWaits = 0;
    t.mock.method(retrySignal, "addEventListener", (event, ...args) => {
      const result = addAbortListener(event, ...args);
      if (event === "abort" && ++registeredWaits === 3) retryWaiting.resolve();
      return result;
    });
    let attempts = 0;
    let failFirst;
    let firstStarted;
    const firstStartedPromise = new Promise((resolve) => {
      firstStarted = resolve;
    });
    const flakyBuild = async (_root, outDir) => {
      attempts += 1;
      if (attempts === 1) {
        firstStarted();
        await new Promise((_resolve, reject) => {
          failFirst = () => reject(new Error("transient build failure"));
        });
      }
      await retryGate.promise;
      mkdirSync(path.join(outDir, "assets"), { recursive: true });
      writeFileSync(path.join(outDir, "index.html"), "<head></head><body>recovered</body>", "utf8");
    };

    const firstCaller = preparePreviewBundle(fakeNext, retrySignal, { buildBundle: flakyBuild });
    await firstStartedPromise;
    const waiterA = preparePreviewBundle(fakeNext, retrySignal, { buildBundle: flakyBuild });
    const waiterB = preparePreviewBundle(fakeNext, retrySignal, { buildBundle: flakyBuild });
    assert.equal(registeredWaits, 2, "Both initial waiters registered before the failure");
    failFirst();
    await assert.rejects(() => firstCaller, /transient build failure/);
    await retryWaiting.promise;
    retryGate.resolve();
    const [dirA, dirB] = await Promise.all([waiterA, waiterB]);
    assert.equal(dirA, dirB);
    assert.equal(attempts, 2, "Concurrent waiters after a failed build must coalesce onto one replacement build");
  }
);

test("scoped Browser handle closes racing contexts, detaches listeners, and isolates context events (#2297)", async (t) => {
  function createFakeSharedBrowser() {
    const emitter = new EventEmitter();
    let seq = 0;
    const liveContexts = new Set();
    let releasePendingContext = null;

    const makeContext = () => {
      const context = new EventEmitter();
      context.id = ++seq;
      context.closed = false;
      context.close = async () => {
        if (context.closed) return;
        context.closed = true;
        liveContexts.delete(context);
        context.emit("close");
      };
      context.newPage = async () => {
        const page = { context: () => context, addInitScript: async () => undefined, close: async () => undefined };
        context.emit("page", page);
        return page;
      };
      liveContexts.add(context);
      return context;
    };

    return Object.assign(emitter, {
      liveContexts,
      isConnected: () => true,
      async newContext(options = {}) {
        if (options.defer) {
          await new Promise((resolve) => {
            releasePendingContext = resolve;
          });
        }
        const ctx = makeContext();
        emitter.emit("context", ctx);
        return ctx;
      },
      async newPage() {
        const ctx = makeContext();
        emitter.emit("context", ctx);
        return ctx.newPage();
      },
      releasePending() {
        releasePendingContext?.();
        releasePendingContext = null;
      },
    });
  }

  const shared = createFakeSharedBrowser();
  const hooksA = [];
  const hooksB = [];
  const handleA = createScopedBrowserHandle({ after: (fn) => hooksA.push(fn) }, shared);
  const handleB = createScopedBrowserHandle({ after: (fn) => hooksB.push(fn) }, shared);

  // Two simultaneous handles isolate "context" events per handle.
  const seenByA = [];
  const seenByB = [];
  handleA.on("context", (ctx) => seenByA.push(ctx.id));
  handleB.on("context", (ctx) => seenByB.push(ctx.id));
  const ctxA = await handleA.newContext();
  const ctxB = await handleB.newContext();
  assert.deepEqual(seenByA, [ctxA.id], "Handle A must only receive its own context events");
  assert.deepEqual(seenByB, [ctxB.id], "Handle B must only receive its own context events");
  assert.equal(shared.listenerCount("context"), 0, "Scoped context listeners must not attach to the shared browser");

  // newPage() emits "context" before creating the first page so context.on("page") sees it.
  const order = [];
  handleB.once("context", (ctx) => {
    order.push(`context:${ctx.id}`);
    ctx.on("page", (page) => order.push(`page:${page.context().id}`));
  });
  const pageB = await handleB.newPage();
  const pageBCtxId = pageB.context().id;
  assert.deepEqual(order, [`context:${pageBCtxId}`, `page:${pageBCtxId}`]);
  await pageB.close();
  assert.equal(pageB.context().closed, true, "Closing a newPage() page should close its owned context");

  // Closing handleA while a newContext() is in flight must close the late-arriving context and never leak it.
  let disconnectedFired = 0;
  handleA.on("disconnected", () => {
    disconnectedFired += 1;
  });
  assert.equal(shared.listenerCount("disconnected"), 1);

  const racingContext = handleA.newContext({ defer: true });
  const closingA = handleA.close();
  assert.equal(handleA.isConnected(), false);
  shared.releasePending();
  await assert.rejects(() => racingContext, /Browser has been closed/);
  await closingA;

  assert.equal(ctxA.closed, true);
  assert.equal(shared.liveContexts.size, 1, "Only handle B's context should remain live");
  assert.equal(shared.liveContexts.has(ctxB), true);
  assert.equal(shared.listenerCount("disconnected"), 0, "Handle A's listeners must detach on close");
  shared.emit("disconnected");
  assert.equal(disconnectedFired, 0);
  await assert.rejects(() => handleA.newPage(), /Browser has been closed/);
  await assert.rejects(() => handleA.newContext(), /Browser has been closed/);

  // Handle B remains live and closes cleanly on its own teardown.
  assert.equal(handleB.isConnected(), true);
  assert.deepEqual(handleB.contexts(), [ctxB]);
  await Promise.all(hooksB.map((fn) => fn()));
  assert.equal(ctxB.closed, true);
  assert.equal(shared.liveContexts.size, 0);
  assert.equal(t.signal.aborted, false);
});

test("safeKillProcessGroup and stopChildProcess reject invalid PIDs with RangeError without calling process.kill (#2711)", async (t) => {
  const viewerMod = await import("../../app/scripts/viewer-process-groups.mjs");
  const viteCacheMod = await import("./vite-cache.mjs");
  const safeKillViewerGroup = viewerMod.safeKillProcessGroup;
  const safeKillProcessGroup = viteCacheMod.safeKillProcessGroup;
  const stopChildProcess = viteCacheMod.stopChildProcess;
  const originalKill = process.kill;
  const calls = [];
  process.kill = (pid, sig) => {
    calls.push([pid, sig]);
    return true;
  };
  t.after(() => {
    process.kill = originalKill;
  });

  const invalidPids = [
    undefined,
    null,
    Number.NaN,
    0,
    1,
    -1,
    -5,
    "1",
    "42",
    1.5,
    true,
    false,
    Number.POSITIVE_INFINITY,
    0x80000000,
    0xffffffff,
    0x100000001,
    Number.MAX_SAFE_INTEGER,
  ];
  for (const badPid of invalidPids) {
    assert.throws(() => safeKillProcessGroup(badPid, "SIGTERM"), RangeError);
    assert.throws(() => safeKillViewerGroup(badPid, "SIGKILL"), RangeError);
    assert.throws(() => stopChildProcess({ exitCode: null, signalCode: null, pid: badPid }, "SIGTERM"), RangeError);
  }
  assert.deepEqual(calls, [], "Invalid PIDs must never reach process.kill");

  // Already-exited children skip signalling without throwing even if pid is missing.
  stopChildProcess({ exitCode: 0, signalCode: null, pid: undefined }, "SIGKILL");
  stopChildProcess({ exitCode: null, signalCode: "SIGTERM", pid: undefined }, "SIGKILL");
  assert.deepEqual(calls, []);

  // Valid integer PID in 2..0x7fffffff forwards -pid to process.kill.
  safeKillProcessGroup(424242, "SIGTERM");
  safeKillViewerGroup(0x7fffffff, "SIGKILL");
  assert.deepEqual(calls, [
    [-424242, "SIGTERM"],
    [-0x7fffffff, "SIGKILL"],
  ]);

  if (process.platform !== "win32") {
    // stopChildProcess suppresses only ESRCH and rethrows EPERM.
    process.kill = () => {
      const err = new Error("No such process");
      err.code = "ESRCH";
      throw err;
    };
    stopChildProcess({ exitCode: null, signalCode: null, pid: 424242 }, "SIGTERM");

    process.kill = () => {
      const err = new Error("Operation not permitted");
      err.code = "EPERM";
      throw err;
    };
    assert.throws(
      () => stopChildProcess({ exitCode: null, signalCode: null, pid: 424242 }, "SIGTERM", { platform: "linux" }),
      (err) => err?.code === "EPERM"
    );

    const darwinKills = [];
    stopChildProcess(
      {
        exitCode: null,
        signalCode: null,
        pid: 424242,
        kill: (sig) => {
          darwinKills.push(sig);
          return true;
        },
      },
      "SIGTERM",
      { platform: "darwin" }
    );
    assert.deepEqual(darwinKills, ["SIGTERM"]);
  }

  // Windows taskkill path passes a 5s timeout, ignores exit 128, and surfaces timeout/errors.
  const winCalls = [];
  stopChildProcess({ exitCode: null, signalCode: null, pid: 424242 }, "SIGTERM", {
    platform: "win32",
    runSpawnSync: (cmd, args, opts) => {
      winCalls.push({ cmd, args, opts });
      return { status: 128, stdout: "", stderr: "ERROR: The process was not found." };
    },
  });
  assert.deepEqual(winCalls, [
    {
      cmd: "taskkill",
      args: ["/PID", "424242", "/T", "/F"],
      opts: { windowsHide: true, encoding: "utf8", timeout: 5_000 },
    },
  ]);

  const timeoutErr = new Error("spawnSync taskkill ETIMEDOUT");
  timeoutErr.code = "ETIMEDOUT";
  assert.throws(
    () =>
      stopChildProcess({ exitCode: null, signalCode: null, pid: 424242 }, "SIGTERM", {
        platform: "win32",
        runSpawnSync: () => ({ status: null, error: timeoutErr, stdout: "", stderr: "" }),
      }),
    (err) => err === timeoutErr
  );

  assert.throws(
    () =>
      stopChildProcess({ exitCode: null, signalCode: null, pid: 424242 }, "SIGTERM", {
        platform: "win32",
        runSpawnSync: () => ({ status: 1, stdout: "", stderr: "ERROR: Access is denied." }),
      }),
    /taskkill \/PID 424242 \/T \/F failed \(status=1\)/
  );
});
