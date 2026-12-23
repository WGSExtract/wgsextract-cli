import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import {
  copyFileSync,
  readdirSync,
  symlinkSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { lintCacheKey } from "../scripts/lint-cached.mjs";

function fixture(t) {
  const work = mkdtempSync(path.join(tmpdir(), "wgse-lint-key-"));
  const root = path.join(work, "gui");
  t.after(() => rmSync(work, { recursive: true, force: true }));
  const put = (name, body) => {
    const file = path.join(root, name);
    mkdirSync(path.dirname(file), { recursive: true });
    writeFileSync(file, body);
    return file;
  };
  put("next/src/consumer.ts", "export const value = 1;\n");
  put("next/eslint.config.js", "export default [];\n");
  put("tsconfig.base.json", "{}\n");
  return { root, put };
}

test("typed lint invalidates every cached consumer when shared or generated types change", (t) => {
  const { root, put } = fixture(t);
  for (const name of ["app/shared/types.ts", "app/shared/generated/server-transport.ts", "tsconfig.base.json"]) {
    const before = lintCacheKey(root);
    put(name, "export type Value = string;\n");
    assert.notEqual(lintCacheKey(root), before, name);
  }
});

test("lint cache keys include actual installed parser code, config, and newly added sources", (t) => {
  const { root, put } = fixture(t);
  for (const name of ["next/node_modules/parser/dist/index.js", "next/eslint.config.js", "next/src/new.ts"]) {
    const before = lintCacheKey(root);
    put(name, "export default 2;\n");
    assert.notEqual(lintCacheKey(root), before, name);
  }
});

test("same-length source edits invalidate lint even with unchanged timestamps; touch alone does not", (t) => {
  const { root, put } = fixture(t);
  const file = put("next/src/value.ts", "export const value = 1;\n");
  const before = lintCacheKey(root);
  const time = new Date("2025-01-01T00:00:00Z");
  utimesSync(file, time, time);
  assert.equal(lintCacheKey(root), before);
  put("next/src/value.ts", "export const value = 2;\n");
  utimesSync(file, time, time);
  assert.notEqual(lintCacheKey(root), before);
});

test("nested generated-looking source folders and deletions invalidate the cache", (t) => {
  const { root, put } = fixture(t);
  for (const name of ["target", "out", "dist"]) {
    const file = put(`next/src/${name}/types.ts`, "export type Id = string;");
    const before = lintCacheKey(root);
    rmSync(file);
    assert.notEqual(lintCacheKey(root), before);
  }
});

function lintFixture(t, launcher) {
  const { root, put } = fixture(t);
  const script = put("next/scripts/lint-cached.mjs", "");
  copyFileSync(path.resolve(import.meta.dirname, "../scripts/lint-cached.mjs"), script);
  put("next/node_modules/eslint/bin/eslint.js", launcher);
  const cache = path.resolve(root, "../out/gui-lint");
  mkdirSync(cache, { recursive: true });
  return { root, put, cache, lint: () => spawnSync(process.execPath, [script], { encoding: "utf8" }) };
}

test("linked source directories run without cache arguments", (t) => {
  const { root, lint } = lintFixture(t, `process.exitCode = process.argv.includes("--cache") ? 1 : 0;`);
  symlinkSync(path.join(root, "next/src"), path.join(root, "linked"), "junction");
  assert.equal(lintCacheKey(root), null);
  const result = lint();
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stderr, /without a cache/);
});

test("lint still runs when its folder is reached through a link", (t) => {
  const { root } = lintFixture(t, `process.exitCode = 7;`);
  const linked = path.join(path.dirname(root), "checkout");
  symlinkSync(root, linked, "junction");
  const result = spawnSync(process.execPath, [path.join(linked, "next/scripts/lint-cached.mjs")], { encoding: "utf8" });
  assert.equal(result.status, 7, result.stderr);
});

test("real ESLint replays a cached failure and preserves the exit code", (t) => {
  const eslint = pathToFileURL(path.resolve(import.meta.dirname, "../node_modules/eslint/bin/eslint.js"));
  const { put, lint, cache } = lintFixture(t, `import(${JSON.stringify(eslint.href)});`);
  put("next/eslint.config.js", `module.exports = [{ files: ["src/*.js"], rules: {"no-debugger": "error"} }];`);
  put("next/src/broken.js", "debugger;");
  for (let i = 0; i < 2; i++) {
    const result = lint();
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stdout, /no-debugger/);
    assert.equal(readdirSync(cache).length, 1);
  }
});

test("an edit during ESLint discards its cache and pruning leaves unrelated files alone", (t) => {
  const { cache, lint } = lintFixture(
    t,
    `
    const fs = require("node:fs");
    fs.writeFileSync(process.argv.at(-1),"stale");
    fs.writeFileSync("src/consumer.ts","export const value = 2;");
  `
  );
  const unrelated = ["notes.cache", "typed-eslint-other.cache", "a".repeat(64) + ".cache"];
  for (const name of unrelated) writeFileSync(path.join(cache, name), "keep");
  for (let i = 0; i < 6; i++) writeFileSync(path.join(cache, `typed-eslint-${String(i).repeat(64)}.cache`), "old");
  const result = lint();
  assert.equal(result.status, 0, result.stderr);
  const names = readdirSync(cache);
  assert.equal(names.length, 4 + unrelated.length);
  for (const name of unrelated) assert.ok(names.includes(name));
  for (const name of names.filter((entry) => !unrelated.includes(entry)))
    assert.match(name, /^typed-eslint-([0-5])\1{63}\.cache$/);
});
