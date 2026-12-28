import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import test from "node:test";

const run = promisify(execFile);
for (const outcome of ["cancelled", "failed", "success"]) {
  test(`#3159 viewer job proof checks the terminal stream result: ${outcome}`, async () => {
    const { stdout } = await run(process.execPath, ["--experimental-test-module-mocks", "--input-type=module", "-e", `
      import assert from 'node:assert/strict';
      import { mock } from 'node:test';
      import { mkdtemp, rm, readFile } from 'node:fs/promises';
      import { tmpdir } from 'node:os';
      import path from 'node:path';
      mock.module('./scripts/wgsextractd-bin.mjs', { namedExports: {
        ensureWgsextractd: () => 'daemon', defaultDesktopAssetArgs: () => [],
        startWgsextractd: async () => ({ url: 'http://127.0.0.1:1', close: async () => {} }),
      } });
      const { verifyViewerJobs } = await import('./scripts/verify-viewer-jobs.mjs');
      const output = await mkdtemp(path.join(tmpdir(), 'viewer-proof-test-'));
      const locator = { click: async () => {}, waitFor: async () => {}, setInputFiles: async () => {}, fill: async () => {}, evaluate: async () => 4, count: async () => 0, filter() { return this; } };
      const result = '${outcome}' === 'cancelled' ? { type: 'cancelled' } : { type: 'complete', result: { exitCode: '${outcome}' === 'failed' ? 1 : 0 } };
      const page = {
        on() {}, goto: async () => {}, url: () => 'http://127.0.0.1:1/classic/',
        locator: () => locator, getByRole: () => locator, frameLocator() { return this; },
        waitForFunction: async () => {}, screenshot: async () => {},
        waitForResponse: async () => ({ text: async () => JSON.stringify(result) + '\\n' }),
      };
      const browser = { newContext: async () => ({ newPage: async () => page, close: async () => {} }) };
      try {
        if ('${outcome}' === 'success') {
          await verifyViewerJobs(browser, output, output);
          const proof = JSON.parse(await readFile(path.join(output, 'viewer-job-proof.json'), 'utf8'));
          assert.equal(proof.exitCode, 0);
          assert.equal(proof.cancelled, false);
        } else {
          await assert.rejects(verifyViewerJobs(browser, output, output), /terminal|success/);
          await assert.rejects(readFile(path.join(output, 'viewer-job-proof.json')), { code: 'ENOENT' });
        }
        console.log('proof checked');
      } finally { await rm(output, { recursive: true, force: true }); }
    `], { cwd: new URL("..", import.meta.url), timeout: 20_000 });
    assert.match(stdout, /proof checked/);
  });
}
