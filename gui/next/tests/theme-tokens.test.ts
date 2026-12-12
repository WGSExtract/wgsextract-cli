import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const srcDir = fileURLToPath(new URL("../src/", import.meta.url));
const stylesDir = join(srcDir, "styles");
const tokensPath = join(stylesDir, "v2-tokens.css");
const shellPath = join(stylesDir, "shell.css");

function walkFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkFiles(full));
    else out.push(full);
  }
  return out;
}

function hexToRgb(hex: string): [number, number, number] {
  const clean = hex.replace("#", "");
  assert.equal(clean.length, 6, `Expected 6-digit hex colour, got ${hex}`);
  return [parseInt(clean.slice(0, 2), 16), parseInt(clean.slice(2, 4), 16), parseInt(clean.slice(4, 6), 16)];
}

function relativeLuminance([r, g, b]: [number, number, number]): number {
  const linear = (channel: number) => {
    const s = channel / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
}

function contrastRatio(a: string, b: string): number {
  const la = relativeLuminance(hexToRgb(a));
  const lb = relativeLuminance(hexToRgb(b));
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
}

test("#2289: theme tokens live in a single v2-tokens.css file with no unused tokens", () => {
  assert.equal(
    existsSync(join(stylesDir, "base-tokens.css")),
    false,
    "base-tokens.css must be merged into v2-tokens.css"
  );
  assert.equal(existsSync(tokensPath), true, "v2-tokens.css must exist");

  const tokensCss = readFileSync(tokensPath, "utf8");
  const defined = [...new Set([...tokensCss.matchAll(/(--[a-zA-Z0-9_-]+)\s*:/g)].map((match) => match[1]))].sort();
  assert.ok(defined.length > 0, "Expected tokens in v2-tokens.css");
  assert.equal(defined.includes("--v2-helix"), false, "--v2-helix gradient token must be removed");

  const otherSources = walkFiles(srcDir)
    .filter((file) => file !== tokensPath)
    .map((file) => readFileSync(file, "utf8"))
    .join("\n");

  const unused = defined.filter((token) => !new RegExp(`${token}(?![a-zA-Z0-9_-])`).test(otherSources));
  assert.deepEqual(unused, [], `Unused tokens in v2-tokens.css: ${unused.join(", ")}`);
});

test("#2289: progress bars use a solid fill rather than a gradient", () => {
  const shellCss = readFileSync(shellPath, "utf8");
  assert.doesNotMatch(shellCss, /--v2-helix/, "shell.css must not reference --v2-helix");
  assert.doesNotMatch(shellCss, /progress[^{]*\{[^}]*gradient/i, "progress bars must use a solid fill");
  assert.match(shellCss, /progress\[value\]::-webkit-progress-value\s*\{[^}]*background:\s*var\(--c-primary\)/);
  assert.match(shellCss, /progress\[value\]::-moz-progress-bar\s*\{[^}]*background:\s*var\(--c-primary\)/);
});

test("#2289: dark-mode primary action colour is neutral/blue (not cyan) with >= 4.5:1 contrast", () => {
  const tokensCss = readFileSync(tokensPath, "utf8");
  const darkBlock = tokensCss.match(/\[data-theme="dark"\]\s*\{([\s\S]*?)\n\}/)?.[1];
  assert.ok(darkBlock, 'Expected [data-theme="dark"] block in v2-tokens.css');

  const token = (name: string) => {
    const match = darkBlock.match(new RegExp(`${name}:\\s*(#[0-9a-fA-F]{6})\\s*;`));
    assert.ok(match?.[1], `Expected hex token ${name} in dark theme`);
    return match[1].toLowerCase();
  };

  const act = token("--v2-act");
  const actHover = token("--v2-act-hover");
  const onAct = token("--v2-on-act");

  assert.notEqual(act, "#2ec5e6", "dark-mode --v2-act must not be bright cyan");
  assert.ok(contrastRatio(act, onAct) >= 4.5, `dark --v2-act (${act}) vs --v2-on-act (${onAct}) contrast below 4.5:1`);
  assert.ok(
    contrastRatio(actHover, onAct) >= 4.5,
    `dark --v2-act-hover (${actHover}) vs --v2-on-act (${onAct}) contrast below 4.5:1`
  );
});
