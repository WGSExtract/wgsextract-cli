import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

const launcher = new URL("../scripts/wgsextractd-bin.mjs", import.meta.url).href;
async function fixture(t, source) {
  const work = await mkdtemp(path.join(tmpdir(), "daemon-lifecycle-"));
  t.after(() => rm(work, { recursive: true, force: true }));
  const child = spawn(process.execPath, ["--input-type=module", "-e", source], {
    env: { ...process.env, TMPDIR: work, TMP: work, TEMP: work }, stdio: ["ignore", "pipe", "pipe"],
  });
  t.after(() => { if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL"); });
  let stderr = "";
  child.stderr.on("data", (chunk) => { stderr += chunk; });
  const [code] = await once(child, "close");
  assert.equal(code, 0, stderr);
  assert.deepEqual(await readdir(work), []);
}

test("#3159 item 54: spawn failure rejects and removes startup scratch", { timeout: 10000 }, async (t) => {
  await fixture(t, `import assert from 'node:assert/strict';
    import { startWgsextractd } from ${JSON.stringify(launcher)};
    await assert.rejects(startWgsextractd({ binary: '/nonexistent/daemon', timeoutMs: 100 }), /ENOENT/);`);
});

test("#3159 item 55: successful daemon shutdown clears its fallback timer", { timeout: 10000 }, async (t) => {
  await fixture(t, `import assert from 'node:assert/strict';
    import { startWgsextractd } from ${JSON.stringify(launcher)};
    const timers = new Set();
    const originalSet = globalThis.setTimeout, originalClear = globalThis.clearTimeout;
    globalThis.setTimeout = (callback, ms, ...args) => {
      const timer = originalSet(() => { timers.delete(timer); callback(...args); }, ms);
      if (ms === 5000) timers.add(timer);
      return timer;
    };
    globalThis.clearTimeout = timer => { timers.delete(timer); originalClear(timer); };
    const daemon = await startWgsextractd({ binary: process.execPath, args: ['-e',
      'require("fs").writeFileSync(process.env.GFC_PORT_FILE,"12345"); setInterval(()=>{},1000)'], stdio: 'ignore' });
    await daemon.close();
    assert.equal(timers.size, 0, 'shutdown must retire its fallback timer');`);
});

test("#3159 item 54: synchronous spawn failure also removes startup scratch", { timeout: 10000 }, async (t) => {
  await fixture(t, `import assert from 'node:assert/strict';
    import { startWgsextractd } from ${JSON.stringify(launcher)};
    await assert.rejects(startWgsextractd({ binary: '\\0' }), /null bytes/);`);
});
