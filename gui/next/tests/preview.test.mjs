import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import test from "node:test";
import { startPreview } from "./preview.mjs";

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
  const url = await startPreview({ signal: controller.signal, after: (hook) => hooks.push(hook) });
  controller.abort();
  assert.equal(await stopsAnswering(url), true);
  await Promise.all(hooks.map((hook) => hook()));
});

test("a preview stops when its test runner is killed (#2011)", { timeout: 30_000 }, async () => {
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
  const [chunk] = await once(runner.stdout, "data");
  runner.kill("SIGKILL");
  assert.equal(await stopsAnswering(chunk.toString().trim()), true);
});
