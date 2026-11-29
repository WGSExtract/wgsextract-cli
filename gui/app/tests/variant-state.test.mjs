import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";
import { fileStateValues } from "../dist/web/src/server/action-runner.js";
import { isGvcfText } from "../dist/web/src/server/variant-state.js";
import { localizeManifest, parseTomlStrings } from "../dist/shared/localization.js";
import { commandContextFromState, disabledReason, isActionVisible } from "../dist/shared/rendering.js";
import { visibleActions } from "../dist/shared/ui-mode.js";

const appRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const wgsExtract = path.resolve(appRoot, "..", "examples", "WGSExtract");

const vcfHeader = [
  "##fileformat=VCFv4.2",
  '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
  "##contig=<ID=chr1,length=1000>",
  "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1",
];
const gatkGvcf = [
  vcfHeader[0],
  '##ALT=<ID=NON_REF,Description="Any other allele">',
  '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">',
  ...vcfHeader.slice(1),
  "chr1\t1\t.\tA\t<NON_REF>\t.\t.\tEND=99\tGT\t0/0",
  "chr1\t100\t.\tC\tT,<NON_REF>\t50\t.\t.\tGT\t0/1",
].join("\n") + "\n";
const plainVcf = [...vcfHeader, "chr1\t100\t.\tC\tT\t50\t.\t.\tGT\t0/1"].join("\n") + "\n";
// A VCF genotyped from gVCFs keeps their ALT and END definitions, but no blocks.
const genotypedVcf = [
  vcfHeader[0],
  '##ALT=<ID=NON_REF,Description="Any other allele">',
  '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">',
  ...vcfHeader.slice(1),
  "chr1\t100\t.\tC\tT\t50\t.\t.\tGT\t0/1",
].join("\n") + "\n";
// WGS Extract's own reference-evidence gVCF: blocks with ALT "." and an END.
const evidenceBlocks = [
  vcfHeader[0],
  '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">',
  ...vcfHeader.slice(1),
  "chr1\t1\t.\tA\t.\t.\t.\tEND=99\tGT\t0/0",
].join("\n") + "\n";

/** One BGZF block holding `text`, as bgzip writes a small VCF. */
function bgzf(text) {
  const gzip = gzipSync(Buffer.from(text, "utf8"));
  const total = gzip.length + 8; // XLEN and the 6-byte BC subfield
  const block = Buffer.alloc(total);
  gzip.copy(block, 0, 0, 10);
  block[3] = (block[3] ?? 0) | 0x04; // FEXTRA
  block.writeUInt16LE(6, 10); // XLEN
  block[12] = 66; // 'B'
  block[13] = 67; // 'C'
  block.writeUInt16LE(2, 14);
  block.writeUInt16LE(total - 1, 16);
  gzip.copy(block, 18, 10);
  return block;
}

test("a gVCF is told by its reference blocks, not header lines a genotyped VCF keeps", () => {
  assert.equal(isGvcfText(gatkGvcf), true);
  assert.equal(isGvcfText(evidenceBlocks), true);
  assert.equal(isGvcfText(plainVcf), false);
  assert.equal(isGvcfText(genotypedVcf), false);
  assert.equal(isGvcfText(`${vcfHeader[0]}\n##GVCFBlock0-20=minGQ=0\n`, false), true); // a BCF's header
});

test("file state reports a VCF's index and whether it is a gVCF", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "vcf-state-"));
  try {
    const gvcf = path.join(dir, "s.g.vcf.gz");
    const vcf = path.join(dir, "s.vcf.gz");
    const plain = path.join(dir, "s.vcf");
    await writeFile(gvcf, bgzf(gatkGvcf));
    await writeFile(`${gvcf}.tbi`, "");
    await writeFile(vcf, bgzf(plainVcf));
    await writeFile(plain, gatkGvcf);
    const state = await fileStateValues({ fieldValues: { gvcf, vcf, plain } }, dir);
    assert.equal(state["gvcf.isGvcf"], "true");
    assert.equal(state["gvcf.isIndexed"], "true");
    assert.equal(state["vcf.isGvcf"], "false");
    assert.equal(state["vcf.isIndexed"], "false");
    assert.equal(state["plain.isGvcf"], "true");
    assert.equal(state["plain.isIndexed"], "false"); // plain text can't be indexed
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("file state tells a BGZF VCF from a vendor's plain-gzip one, and reads both", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "vcf-bgzf-"));
  try {
    const bgzipped = path.join(dir, "s.vcf.gz");
    const vendor = path.join(dir, "vendor.g.vcf.gz");
    const plain = path.join(dir, "s.vcf");
    await writeFile(bgzipped, bgzf(plainVcf));
    await writeFile(vendor, gzipSync(Buffer.from(gatkGvcf, "utf8")));
    await writeFile(plain, plainVcf);
    const state = await fileStateValues({ fieldValues: { bgzipped, vendor, plain } }, dir);
    assert.equal(state["bgzipped.isBgzf"], "true");
    assert.equal(state["vendor.isBgzf"], "false");
    assert.equal(state["plain.isBgzf"], "false");
    assert.equal(state["vendor.isGvcf"], "true"); // read from plain gzip too
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

async function extractVcfPage() {
  const manifestRaw = (await readFile(path.join(wgsExtract, "manifest.json"), "utf8")).replace(/^\s*\/\/.*$/gm, "");
  const manifest = JSON.parse(manifestRaw);
  manifest.pages = await Promise.all(
    manifest.pages.map(async (name) => JSON.parse(await readFile(path.join(wgsExtract, "pages", name), "utf8"))),
  );
  const strings = parseTomlStrings(await readFile(path.join(wgsExtract, "strings", "strings.en.toml"), "utf8"));
  const localized = localizeManifest(manifest, strings);
  return { manifest: localized, page: localized.pages.find((page) => page.id === "extract-vcf") };
}

test("VCF Management starts with Index (Unindex once indexed), BGZF, then To VCF for a gVCF", async () => {
  const { manifest, page } = await extractVcfPage();
  const management = page.sections.find((section) => section.id === "vcf-management");
  const buttons = (uiMode, { isIndexed = "false", isGvcf = "false", isBgzf = "true" }) => {
    const context = {
      ...commandContextFromState({ manifest, uiMode, fieldValues: { vcf_path: "/tmp/s.vcf.gz" } }),
      fileStateValues: { "vcf_path.isIndexed": isIndexed, "vcf_path.isGvcf": isGvcf, "vcf_path.isBgzf": isBgzf },
    };
    return visibleActions(management.actions, uiMode)
      .filter((action) => isActionVisible(action, context))
      .slice(0, 3)
      .map((action) => [action.title, disabledReason(action, context) ?? null]);
  };
  const notGvcf = "Select a gVCF: this file is a regular VCF already.";
  const isBgzf = "This VCF is BGZF compressed already.";
  const notBgzf = "Recompress it with BGZF first: a gzip or uncompressed VCF can't be indexed.";
  for (const uiMode of ["basic", "advanced"]) {
    assert.deepEqual(buttons(uiMode, {}), [["Index", null], ["BGZF", isBgzf], ["To VCF", notGvcf]]);
    assert.deepEqual(buttons(uiMode, { isIndexed: "true", isGvcf: "true" }), [["Unindex", null], ["BGZF", isBgzf], ["To VCF", null]]);
    // A vendor's plain-gzip VCF: BGZF is the way to an index.
    assert.deepEqual(buttons(uiMode, { isBgzf: "false" }), [["Index", notBgzf], ["BGZF", null], ["To VCF", notGvcf]]);
  }
});

test("Variant Table is the page's last section, with its options", async () => {
  const { page } = await extractVcfPage();
  const last = page.sections.at(-1);
  assert.equal(last.title, "Variant Table");
  assert.deepEqual(last.actions.map((action) => action.id), ["vcf-table"]);
  const management = page.sections.find((section) => section.id === "vcf-management");
  for (const control of last.controls) {
    assert.ok(!management.controls.some((other) => other.id === control.id), control.id);
  }
  assert.ok(last.controls.some((control) => control.id === "vcf_table_format"));
});
