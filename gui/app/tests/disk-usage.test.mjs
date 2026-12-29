import assert from "node:assert/strict";
import { mkdtemp, writeFile, mkdir, link, symlink, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import * as disk from "../../examples/WGSExtract/transforms/disk-usage.mjs";
import { ensureWgsextractd } from "../scripts/wgsextractd-bin.mjs";

async function fixture(t) {
  const root = await mkdtemp(path.join(os.tmpdir(), "disk-usage-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  await mkdir(path.join(root, "first"));
  await mkdir(path.join(root, "second"));
  await writeFile(path.join(root, "first", "data"), "1234567");
  await link(path.join(root, "first", "data"), path.join(root, "second", "alias"));
  await writeFile(path.join(root, "second", "other"), "abc");
  return root;
}

test("disk usage native bridge preserves cross-root hardlinks and exclusions", async (t) => {
  assert.equal(typeof disk.recursiveDirectoryUsage, "function");
  const daemonPath = await ensureWgsextractd();
  const root = await fixture(t);
  const seenInodes = new Set();
  const options = { platform: "win32", daemonPath, seenInodes, warn: (message) => assert.fail(message) };
  assert.deepEqual(await disk.recursiveDirectoryUsage(path.join(root, "first"), options), { bytes: 7, identity: "full" });
  assert.deepEqual(await disk.recursiveDirectoryUsage(path.join(root, "second"), options), { bytes: 3, identity: "full" });
  assert.equal((await disk.recursiveDirectoryUsage(root, { ...options, seenInodes: new Set(), excludePaths: [path.join(root, "second")] })).bytes, 7);
  assert.equal((await disk.recursiveDirectoryUsage(path.join(root, "missing"), options)).bytes, 0);
  await symlink(path.join(root, "first"), path.join(root, "root-link"), process.platform === "win32" ? "junction" : "dir");
  assert.equal((await disk.recursiveDirectoryUsage(path.join(root, "root-link"), { ...options, seenInodes: new Set() })).bytes, 7);
  assert.equal((await disk.recursiveDirectoryUsage(root, { ...options, seenInodes: new Set() })).bytes, 10);
});

test("disk usage bridge launch failure falls back explicitly to legacy identity", async (t) => {
  assert.equal(typeof disk.recursiveDirectoryUsage, "function");
  const root = await fixture(t);
  const warnings = [];
  const result = await disk.recursiveDirectoryUsage(root, {
    platform: "win32", daemonPath: path.join(root, "no-daemon"), warn: (message) => warnings.push(message),
  });
  assert.deepEqual(result, { bytes: 10, identity: "legacy" });
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /legacy.*identity/i);
});

test("disk usage Unix result retains bigint walker", async (t) => {
  assert.equal(typeof disk.recursiveDirectoryUsage, "function");
  const root = await fixture(t);
  assert.deepEqual(await disk.recursiveDirectoryUsage(root, { platform: "linux" }), { bytes: 10, identity: "full" });
});

test("disk usage nonzero daemon exit falls back without changing native identities", async (t) => {
  const root = await fixture(t);
  const seenInodes = new Set(["full:1:7"]);
  const warnings = [];
  const result = await disk.recursiveDirectoryUsage(root, {
    platform: "win32", daemonPath: process.execPath, seenInodes, warn: (message) => warnings.push(message),
  });
  assert.deepEqual(result, { bytes: 10, identity: "legacy" });
  assert.equal(warnings.length, 1);
  assert.ok(seenInodes.has("full:1:7"));
});
