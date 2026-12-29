import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), "palette-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  for (const file of [
    "gui/next/scripts/ancestry-region-colours.mjs",
    "scripts/ancestry_reference/regions.py",
    "gui/next/src/styles/v2-tokens.css",
    "gui/next/src/guided/ancestry-colours.ts",
  ]) {
    const dest = join(root, file);
    mkdirSync(dirname(dest), { recursive: true });
    writeFileSync(dest, readFileSync(new URL(`../../../${file}`, import.meta.url)));
  }
  return {
    root,
    run: (...args) =>
      execFileSync(process.execPath, [join(root, "gui/next/scripts/ancestry-region-colours.mjs"), ...args], {
        encoding: "utf8",
        stdio: "pipe",
        timeout: 10_000,
      }),
  };
}

test("#3159: missing --panel value fails rather than selecting the default", (t) => {
  const { run } = fixture(t);
  assert.throws(() => run("--report", "--panel"), /--panel requires a path/);
});

test("#3159: invalid TypeScript marker leaves palette CSS unchanged", (t) => {
  const { root, run } = fixture(t);
  const css = join(root, "gui/next/src/styles/v2-tokens.css");
  const before = readFileSync(css, "utf8").replace(/(--v2-ar-[a-z-]+:)[^;]+;/, "$1 #abcdef;");
  writeFileSync(css, before);
  writeFileSync(join(root, "gui/next/src/guided/ancestry-colours.ts"), "// missing generated block\n");
  assert.throws(() => run(), /no generated block/);
  assert.equal(readFileSync(css, "utf8"), before);
});
