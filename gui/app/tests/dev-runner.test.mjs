import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { bundleArgument, supervise, watchBundle } from "../scripts/dev.mjs";

function waitingChild() {
  return spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" });
}

test("development runner stops the sibling when one child fails", { timeout: 15000 }, async () => {
  const sibling = waitingChild();
  const failing = spawn(process.execPath, ["-e", "process.exit(7)"], { stdio: "ignore" });
  assert.equal(await supervise([sibling, failing]).done, 7);
  assert.ok(sibling.exitCode !== null || sibling.signalCode !== null);
});

test("development runner stops siblings on a spawn failure", { timeout: 15000 }, async () => {
  const sibling = waitingChild();
  const missing = spawn("wgsextract-gui-nonexistent-test-executable", [], { stdio: "ignore" });
  assert.equal(await supervise([sibling, missing]).done, 1);
  assert.ok(sibling.exitCode !== null || sibling.signalCode !== null);
});

test("development runner's explicit stop waits for child cleanup", { timeout: 15000 }, async () => {
  const children = [waitingChild(), waitingChild()];
  const runner = supervise(children);
  runner.stop(130);
  assert.equal(await runner.done, 130);
  for (const child of children) assert.ok(child.exitCode !== null || child.signalCode !== null);
});

test("development runner finds the bundle folder it serves", () => {
  const cwd = path.resolve("/work/gui/app");
  assert.equal(bundleArgument(["--bundle", "../examples/WGSExtract", "--port", "8790"], cwd), path.resolve(cwd, "../examples/WGSExtract"));
  assert.equal(bundleArgument(["--port", "8790", "--bundle=../b"], cwd), path.resolve(cwd, "../b"));
  assert.equal(bundleArgument(["--port", "8790"], cwd), null);
});

test("a bundle edit restarts the development server once it settles", { timeout: 15000 }, async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "dev-bundle-"));
  await mkdir(path.join(dir, "pages"));
  let changes = 0;
  const watcher = watchBundle(dir, () => { changes += 1; }, { debounceMs: 200 });
  try {
    await new Promise((resolve) => setTimeout(resolve, 100));
    await writeFile(path.join(dir, ".workspace-sync.json"), "{}"); // not bundle content
    await new Promise((resolve) => setTimeout(resolve, 500));
    assert.equal(changes, 0);
    // A page and its strings saved together are one restart, not two.
    await writeFile(path.join(dir, "pages", "extract-vcf.json"), "{}");
    await writeFile(path.join(dir, "strings.en.toml"), "");
    await new Promise((resolve) => setTimeout(resolve, 800));
    assert.equal(changes, 1);
  } finally {
    watcher.close();
    await rm(dir, { recursive: true, force: true });
  }
});
