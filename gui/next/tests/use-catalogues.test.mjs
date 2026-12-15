import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readdirSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { catalogueStamp, loadCachedCatalogues } from "./use-catalogues.mjs";

test("catalogue cache hashes file bytes so a same-length, same-mtime edit invalidates the cache (#2297)", async (t) => {
  const tempDir = mkdtempSync(path.join(tmpdir(), "wgse-catalogue-cache-"));
  t.after(() => rmSync(tempDir, { recursive: true, force: true }));

  const cacheDir = path.join(tempDir, "node_modules");
  mkdirSync(cacheDir, { recursive: true });
  const scriptPath = path.join(tempDir, "locale-catalogues.mjs");
  const enPath = path.join(tempDir, "strings.en.toml");
  const dePath = path.join(tempDir, "strings.de.toml");
  writeFileSync(scriptPath, "export const v = 1;\n", "utf8");
  writeFileSync(enPath, '"next.greeting" = "hello"\n', "utf8");
  writeFileSync(dePath, '"next.greeting" = "hallo"\n', "utf8");

  const fixedTime = new Date(1_700_000_000_000);
  utimesSync(enPath, fixedTime, fixedTime);
  const beforeStat = statSync(enPath);

  const localePaths = [
    ["en", enPath],
    ["de", dePath],
  ];
  let loadCalls = 0;
  let currentGreeting = "hello";
  const load = async () => {
    loadCalls += 1;
    return { en: { "next.greeting": currentGreeting }, de: { "next.greeting": "hallo" } };
  };

  const first = await loadCachedCatalogues({ cacheDir, scriptPath, localePaths, load });
  assert.equal(loadCalls, 1);
  assert.equal(first.en["next.greeting"], "hello");
  const firstStamp = catalogueStamp({ scriptPath, localePaths });

  // Unchanged content hits the JSON cache without invoking load again.
  const second = await loadCachedCatalogues({ cacheDir, scriptPath, localePaths, load });
  assert.equal(loadCalls, 1);
  assert.deepEqual(second, first);

  // Overwrite with an equal-length value and restore the exact original mtime.
  currentGreeting = "world";
  writeFileSync(enPath, '"next.greeting" = "world"\n', "utf8");
  utimesSync(enPath, beforeStat.atime, beforeStat.mtime);
  const afterStat = statSync(enPath);
  assert.equal(afterStat.size, beforeStat.size, "Precondition: edited TOML must have the exact same byte length");
  assert.equal(afterStat.mtimeMs, beforeStat.mtimeMs, "Precondition: edited TOML must have the exact same mtime");

  const secondStamp = catalogueStamp({ scriptPath, localePaths });
  assert.notEqual(secondStamp, firstStamp, "Content hash must change on same-length, same-mtime edit");

  const third = await loadCachedCatalogues({ cacheDir, scriptPath, localePaths, load });
  assert.equal(loadCalls, 2, "Cache must invalidate and reload after a same-length, same-mtime byte edit");
  assert.equal(third.en["next.greeting"], "world");

  const cacheEntries = readdirSync(cacheDir);
  assert.deepEqual(cacheEntries, [`.next-test-catalogues-${secondStamp}.json`]);

  // Concurrent misses in the same process write distinct temp files and leave no stray .tmp files.
  rmSync(path.join(cacheDir, `.next-test-catalogues-${secondStamp}.json`), { force: true });
  const writtenTempFiles = [];
  const trackingWriteFile = (filePath, data, encoding) => {
    writtenTempFiles.push(filePath);
    return writeFileSync(filePath, data, encoding);
  };
  let concurrentArrived = 0;
  let releaseConcurrentLoad;
  const bothLoading = new Promise((resolve) => {
    releaseConcurrentLoad = resolve;
  });
  const concurrentLoad = async () => {
    concurrentArrived += 1;
    if (concurrentArrived === 2) releaseConcurrentLoad();
    await bothLoading;
    return load();
  };
  const [concurrentA, concurrentB] = await Promise.all([
    loadCachedCatalogues({ cacheDir, scriptPath, localePaths, load: concurrentLoad, writeFile: trackingWriteFile }),
    loadCachedCatalogues({ cacheDir, scriptPath, localePaths, load: concurrentLoad, writeFile: trackingWriteFile }),
  ]);
  assert.deepEqual(concurrentA, third);
  assert.deepEqual(concurrentB, third);
  assert.equal(writtenTempFiles.length, 2, "Expected both concurrent misses to write a temp file");
  assert.notEqual(
    writtenTempFiles[0],
    writtenTempFiles[1],
    "Concurrent same-process cache writes must use distinct temp filenames"
  );
  for (const tmpPath of writtenTempFiles) {
    assert.equal(path.dirname(tmpPath), cacheDir);
    assert.equal(tmpPath.endsWith(".tmp"), true);
  }
  assert.deepEqual(readdirSync(cacheDir), [`.next-test-catalogues-${secondStamp}.json`]);
});
