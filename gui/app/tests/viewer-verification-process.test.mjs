import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import test from "node:test";

const run = promisify(execFile);
test("#3159 failed Windows taskkill falls back without waiting for the verifier", { skip: process.platform !== "win32" }, async () => {
  const { stdout } = await run(process.execPath, ["--experimental-test-module-mocks", "--input-type=module", "-e", `
    import assert from 'node:assert/strict';
    import { mock } from 'node:test';
    import * as childProcess from 'node:child_process';
    mock.module('node:child_process', { namedExports: { ...childProcess, spawn: (exe, args, options) => {
      if (exe === 'taskkill.exe') return childProcess.spawn(process.execPath, ['-e', 'process.exit(1)'], options);
      return childProcess.spawn(exe, args, options);
    } } });
    const { runViewerVerification } = await import('./scripts/viewer-verification-process.mjs');
    const started = Date.now();
    await assert.rejects(runViewerVerification(['-e', 'setTimeout(() => process.exit(0), 2000)'], { timeout: 50 }), /taskkill|timed out/);
    assert.ok(Date.now() - started < 1500, 'fallback must stop the live child');
    console.log('fallback passed');
  `], { cwd: new URL("..", import.meta.url), timeout: 10_000 });
  assert.match(stdout, /fallback passed/);
});
