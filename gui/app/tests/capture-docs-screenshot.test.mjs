import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import test from "node:test";

const run = promisify(execFile);
test("#3159 screenshot cleanup continues after browser close rejects", async () => {
  const { stdout } = await run(process.execPath, ["--experimental-test-module-mocks", "--input-type=module", "-e", `
    import assert from 'node:assert/strict';
    import { mock } from 'node:test';
    import { mkdtemp, mkdir, writeFile, rm, access } from 'node:fs/promises';
    import { tmpdir } from 'node:os';
    import path from 'node:path';
    const app = await mkdtemp(path.join(tmpdir(), 'screenshot-test-'));
    let scratch, closed = false;
    try {
      const scripts = path.join(app, 'examples/EmbeddedBundle/scripts');
      await mkdir(scripts, { recursive: true });
      await writeFile(path.join(scripts, 'wgsextract-release-tag.txt'), 'v1.2.3');
      const page = { setDefaultTimeout() {}, async route() {}, async goto() { throw Error('navigation failed'); } };
      mock.module('playwright', { namedExports: { chromium: { launch: async () => ({ newPage: async () => page, close: async () => { throw Error('close failed'); } }) } } });
      mock.module('./scripts/wgsextractd-bin.mjs', { namedExports: {
        daemonBinaryName: () => 'wgsextractd',
        startWgsextractd: async ({ args }) => {
          scratch = path.dirname(args[args.indexOf('--workspace-dir') + 1]);
          return { url: 'http://127.0.0.1:1', close: async () => { closed = true; } };
        },
      } });
      process.argv = [process.execPath, '--app', app, '--out', path.join(app, 'capture.png')];
      await assert.rejects(import('./scripts/capture-docs-screenshot.mjs'), /close failed/);
      assert.equal(closed, true, 'daemon cleanup must run');
      await assert.rejects(access(scratch), { code: 'ENOENT' });
      console.log('cleanup passed');
    } finally {
      if (scratch) await rm(scratch, { recursive: true, force: true });
      await rm(app, { recursive: true, force: true });
    }
  `], { cwd: new URL("..", import.meta.url), timeout: 20_000 });
  assert.match(stdout, /cleanup passed/);
});
