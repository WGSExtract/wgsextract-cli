import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { WGSE_ICON_NAMES, fileTagIcon, parseWgseSvg, toolIcon, type WgseIconName } from "../src/icons/wgse-icons.ts";
import { jobIcon } from "../src/jobs/details.ts";
import { catalog } from "../src/tools/catalog.ts";

const srcDir = fileURLToPath(new URL("../src/", import.meta.url));
const svgDir = fileURLToPath(new URL("../src/icons/wgse/", import.meta.url));
const allowedRoot =
  '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">';

test("wgse icon directory matches the 16-icon set and grammar", () => {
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

test("#2780: FASTQ read endpoints leave a visible gap between round caps", () => {
  const reads = parseWgseSvg(readFileSync(`${svgDir}fastq.svg`, "utf8")).map((node) => {
    const match = /^M([\d.]+) ([\d.]+)l(-?[\d.]+)[,\s]*(-?[\d.]+)$/.exec(node.attrs.d ?? "");
    assert.ok(match, "Each FASTQ read must remain a straight segment");
    const [, x, y, dx, dy] = match.map(Number);
    assert.ok(x !== undefined && y !== undefined && dx !== undefined && dy !== undefined);
    return [
      [x, y],
      [x + dx, y + dy],
    ] as const;
  });
  for (const [index, read] of reads.entries()) {
    for (const other of reads.slice(index + 1)) {
      for (const [x, y] of read) {
        for (const [otherX, otherY] of other) {
          // Two 1-unit round caps plus a 1-unit clear gap at the 24-unit viewBox size.
          assert.ok(Math.hypot(x - otherX, y - otherY) >= 3, "FASTQ read caps must stay visibly separate");
        }
      }
    }
  }
});

test("#2780: Classic file-type icons share Next geometry but retain their separate stroke weight", () => {
  for (const [classic, next] of [
    ["bam", "genome"],
    ["fastq", "fastq"],
    ["microarray", "microarray"],
  ]) {
    const raw = readFileSync(new URL(`../../resources/BuiltinIcons/wgse/${classic}.svg`, import.meta.url), "utf8");
    assert.match(raw, /stroke-width="1\.75"/);
    assert.deepEqual(parseWgseSvg(raw), parseWgseSvg(readFileSync(`${svgDir}${next}.svg`, "utf8")));
  }
});

test("fileTagIcon maps genome, variant, microarray, dFASTA, hFASTA, and FASTQ tags", () => {
  assert.equal(fileTagIcon("BAM"), "genome");
  assert.equal(fileTagIcon("cram"), "genome");
  assert.equal(fileTagIcon("VCF"), "vcf");
  assert.equal(fileTagIcon("gVCF"), "vcf");
  assert.equal(fileTagIcon("BCF"), "vcf");
  assert.equal(fileTagIcon("RAW"), "microarray");
  assert.equal(fileTagIcon("KIT"), "microarray");
  assert.equal(fileTagIcon("dFASTA"), "dfasta");
  assert.equal(fileTagIcon("hFASTA"), "hfasta");
  assert.equal(fileTagIcon("HFASTA"), "hfasta");
  assert.equal(fileTagIcon("HFNA"), "hfasta");
  assert.equal(fileTagIcon(" hfna "), "hfasta");
  assert.equal(fileTagIcon("DFNA"), "dfasta");
  assert.notDeepEqual(
    parseWgseSvg(readFileSync(`${svgDir}hfasta.svg`, "utf8")),
    parseWgseSvg(readFileSync(`${svgDir}dfasta.svg`, "utf8"))
  );
  assert.equal(fileTagIcon("FASTQ"), "fastq");
  assert.equal(fileTagIcon("fastq"), "fastq");
  assert.equal(fileTagIcon("UNKNOWN"), undefined);
});

test("tool icon mappings cover real catalog entries and finalized icon names", () => {
  const validNames = new Set<string>(WGSE_ICON_NAMES);
  const catalogSlugs = new Set(catalog.map((entry) => entry.slug));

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

test("#2289: jobIcon maps job ops to finalized WGSE icons and leaves unknown ops undefined", () => {
  assert.equal(jobIcon("reads/realign"), "reference-genome");
  assert.equal(jobIcon("call/all"), "vcf");
  assert.equal(jobIcon("call/small"), "vcf");
  assert.equal(jobIcon("ancestry/admixture"), "ancestry");
  assert.equal(jobIcon("lineage/y"), "haplogroup");
  assert.equal(jobIcon("lineage/ystr"), "y-chromosome");
  assert.equal(jobIcon("microarray/make"), "microarray");
  assert.equal(jobIcon("unknown/op"), undefined);
  assert.equal(jobIcon(undefined), undefined);
});

test("#2289: New UI enforces fixed icon metaphors and two icon sizes (16 and 18)", () => {
  const svelteFiles: string[] = [];
  const walk = (dir: string) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name.endsWith(".svelte")) svelteFiles.push(full);
    }
  };
  walk(srcDir);

  const allowedSizes = new Set(["16", "18"]);
  const badSizes: string[] = [];
  const badImports: string[] = [];

  for (const file of svelteFiles) {
    const rel = file.slice(srcDir.length);
    const source = readFileSync(file, "utf8");
    const lucideLocals = new Set<string>();
    for (const match of source.matchAll(/import\s*\{([^}]+)\}\s*from\s*["']@lucide\/svelte["']/gs)) {
      const specs = (match[1] ?? "")
        .split(",")
        .map((part) => part.trim())
        .filter(Boolean);
      const imported = specs.map((spec) => spec.split(/\s+as\s+/)[0]?.trim()).filter(Boolean);
      for (const spec of specs) {
        const local = spec
          .split(/\s+as\s+/)
          .pop()
          ?.trim();
        if (local) lucideLocals.add(local);
      }
      for (const forbidden of ["Terminal", "Server"]) {
        if (imported.includes(forbidden)) badImports.push(`${rel}: ${forbidden}`);
      }
      if (rel === "Sidebar.svelte" && imported.includes("Wrench")) {
        badImports.push(`${rel}: Wrench (reserved for fix actions)`);
      }
    }
    for (const match of source.matchAll(/<([A-Za-z][A-Za-z0-9_.]*)[^>]*\bsize=\{(\d+)\}/g)) {
      const [, tag, size] = match;
      if (!tag || !size) continue;
      const isIcon = lucideLocals.has(tag) || tag === "WgseIcon" || /icon$/i.test(tag);
      if (isIcon && !allowedSizes.has(size)) badSizes.push(`${rel}: <${tag} size={${size}}>`);
    }
    for (const match of source.matchAll(/catalogIcon\([^)]*,\s*(\d+)\)/g)) {
      if (match[1] && !allowedSizes.has(match[1])) badSizes.push(`${rel}: catalogIcon size ${match[1]}`);
    }
  }

  assert.deepEqual(badImports, [], `Forbidden Lucide icon imports: ${badImports.join(", ")}`);
  assert.deepEqual(badSizes, [], `Icons must use size 16 or 18 only: ${badSizes.join(", ")}`);
});
