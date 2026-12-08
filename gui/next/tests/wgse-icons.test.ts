import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import test from "node:test";
import {
  WGSE_ICON_NAMES,
  fileTagIcon,
  parseWgseSvg,
  toolGroupIcon,
  toolIcon,
  type WgseIconName,
} from "../src/icons/wgse-icons.ts";
import { catalog, groupOrder } from "../src/tools/catalog.ts";

const svgDir = fileURLToPath(new URL("../src/icons/wgse/", import.meta.url));
const allowedRoot =
  '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">';

test("wgse icon directory matches the finalized 14-icon set and grammar", () => {
  const files = readdirSync(svgDir)
    .filter((entry) => entry.endsWith(".svg"))
    .sort();
  const expectedFiles = [...WGSE_ICON_NAMES].map((name) => `${name}.svg`).sort();
  assert.deepEqual(files, expectedFiles);

  for (const name of WGSE_ICON_NAMES) {
    const raw = readFileSync(`${svgDir}${name}.svg`, "utf8").trim();
    const lines = raw.split(/\r?\n/);
    assert.equal(lines[0], allowedRoot, `${name}.svg must use the standard Lucide root <svg>`);
    assert.equal(lines.at(-1), "</svg>", `${name}.svg must end with </svg>`);

    const innerLines = lines.slice(1, -1).map((line) => line.trim());
    assert.ok(innerLines.length > 0, `${name}.svg must contain at least one primitive`);
    for (const line of innerLines) {
      assert.match(line, /^<(path|rect|circle|ellipse)\s+[^>]+\/>$/, `${name}.svg invalid child: ${line}`);
      assert.doesNotMatch(line, /\b(fill|transform|opacity|stroke-dasharray)=/, `${name}.svg forbids ${line}`);
    }

    const parsed = parseWgseSvg(raw);
    assert.equal(parsed.length, innerLines.length, `${name}.svg parsed element count mismatch`);
    for (const node of parsed) {
      assert.ok(Object.keys(node.attrs).length > 0, `${name}.svg primitive missing attributes`);
    }
  }
});

test("fileTagIcon maps genome, variant, and microarray tags and leaves FASTQ on Lucide", () => {
  assert.equal(fileTagIcon("BAM"), "genome");
  assert.equal(fileTagIcon("cram"), "genome");
  assert.equal(fileTagIcon("VCF"), "vcf");
  assert.equal(fileTagIcon("gVCF"), "vcf");
  assert.equal(fileTagIcon("BCF"), "vcf");
  assert.equal(fileTagIcon("RAW"), "microarray");
  assert.equal(fileTagIcon("KIT"), "microarray");
  assert.equal(fileTagIcon("FASTQ"), undefined);
  assert.equal(fileTagIcon("UNKNOWN"), undefined);
});

test("tool and category icon mappings cover real catalog entries and finalized icon names", () => {
  const validNames = new Set<string>(WGSE_ICON_NAMES);
  const catalogSlugs = new Set(catalog.map((entry) => entry.slug));

  for (const group of groupOrder) {
    const icon = toolGroupIcon(group);
    if (icon !== undefined) assert.ok(validNames.has(icon), `Invalid group icon ${icon} for ${group}`);
  }
  assert.equal(toolGroupIcon("Align"), "reference-genome");
  assert.equal(toolGroupIcon("Call variants"), "vcf");
  assert.equal(toolGroupIcon("Quality"), "coverage");
  assert.equal(toolGroupIcon("Extract"), "chromosome");
  assert.equal(toolGroupIcon("Lineage"), "haplogroup");
  assert.equal(toolGroupIcon("Files"), undefined);

  const expectedToolIcons: ReadonlyArray<readonly [string, WgseIconName | undefined]> = [
    ["realign", "reference-genome"],
    ["align", "reference-genome"],
    ["call-variants", "vcf"],
    ["coverage", "coverage"],
    ["coverage-sample", "coverage"],
    ["microarray", "microarray"],
    ["diploid-consensus", "dfasta"],
    ["y-chromosome", "y-chromosome"],
    ["mtdna", "mtdna"],
    ["y-haplogroup", "haplogroup"],
    ["mt-haplogroup", "haplogroup"],
    ["ancestry-proportions", "ancestry"],
    ["relatedness", "relatives"],
    ["trio", "relatives"],
    ["region", "chromosome"],
    ["report", "person-genome"],
    ["merge-fastq", undefined],
    ["split-fastq", undefined],
  ];
  for (const [slug, expected] of expectedToolIcons) {
    assert.ok(catalogSlugs.has(slug), `Expected catalog slug ${slug}`);
    assert.equal(toolIcon(slug), expected, `Unexpected icon for ${slug}`);
  }

  for (const entry of catalog) {
    const icon = toolIcon(entry.slug);
    if (icon !== undefined) assert.ok(validNames.has(icon), `Invalid tool icon ${icon} for ${entry.slug}`);
  }
});
