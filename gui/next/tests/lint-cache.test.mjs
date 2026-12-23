import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { lintCacheKey } from "../scripts/lint-cached.mjs";

function fixture(t) {
  const root = mkdtempSync(path.join(tmpdir(), "wgse-lint-key-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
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
