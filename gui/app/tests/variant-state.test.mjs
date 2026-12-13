import assert from "node:assert/strict";
import { mkdtemp, open, readFile, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";
import { fileStateValues } from "../dist/web/src/server/action-runner.js";
import { setNoRecallOpenerForTest } from "../dist/web/src/server/cloud-offline.js";
import { isBgzfVariantFile, isGvcfFile, isGvcfText } from "../dist/web/src/server/variant-state.js";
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

/** One BGZF block holding `content` (text, or bytes as they are), as bgzip writes a small file. */
function bgzf(content) {
  const gzip = gzipSync(Buffer.isBuffer(content) ? content : Buffer.from(content, "utf8"));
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

/** A BGZF BCF holding one record with `alleles` (REF first) spanning `span` bases. */
function bcf(alleles, span) {
  const text = Buffer.from("##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n\0", "latin1");
  const typedString = (value) => Buffer.concat([Buffer.from([(value.length << 4) | 7]), Buffer.from(value, "latin1")]);
  const fixed = Buffer.alloc(24);
  fixed.writeInt32LE(0, 0); // CHROM
  fixed.writeInt32LE(0, 4); // POS
  fixed.writeInt32LE(span, 8);
  fixed.writeFloatLE(0, 12); // QUAL
  fixed.writeUInt32LE(alleles.length << 16, 16);
  fixed.writeUInt32LE(0, 20);
  const shared = Buffer.concat([fixed, typedString("."), ...alleles.map(typedString)]);
  const lengths = Buffer.alloc(8);
  lengths.writeUInt32LE(shared.length, 0);
  lengths.writeUInt32LE(0, 4);
  const textLength = Buffer.alloc(4);
  textLength.writeUInt32LE(text.length, 0);
  return bgzf(Buffer.concat([Buffer.from("BCF\x02\x02", "latin1"), textLength, text, lengths, shared]));
}

test("a BCF gVCF is told by its records, not only its header (PR #1740 review)", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "bcf-state-"));
  try {
    const files = {
      symbolic: bcf(["A", "<*>"], 99), // bcftools/DeepVariant block
      evidence: bcf(["A"], 99), // no ALT, spanning to its END
      calls: bcf(["A", "T"], 1),
    };
    const fieldValues = {};
    for (const [name, data] of Object.entries(files)) {
      fieldValues[name] = path.join(dir, `${name}.bcf`);
      await writeFile(fieldValues[name], data);
    }
    const state = await fileStateValues({ fieldValues }, dir);
    assert.equal(state["symbolic.isGvcf"], "true");
    assert.equal(state["evidence.isGvcf"], "true");
    assert.equal(state["calls.isGvcf"], "false");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("#2645: fileStateValues and variant helpers skip reading online-only VCF files", async () => {
  const dir = await realpath(await mkdtemp(path.join(tmpdir(), "vcf-online-only-")));
  try {
    const gvcf = path.join(dir, "cloud.g.vcf.gz");
    await writeFile(gvcf, bgzf(gatkGvcf));
    const checked = [];
    const checker = async (filePath) => {
      checked.push(filePath);
      return filePath === gvcf;
    };
    const state = await fileStateValues({ fieldValues: { vcf_path: gvcf } }, dir, checker);
    assert.equal(state["vcf_path.exists"], "true");
    assert.equal(state["vcf_path.isGvcf"], "false");
    assert.equal(state["vcf_path.isBgzf"], "false");
    assert.equal(await isGvcfFile(gvcf, checker), false);
    assert.equal(await isBgzfVariantFile(gvcf, checker), false);
    assert.ok(checked.includes(gvcf));

    // A symlink probes the actual resolved target and never opens it when online-only.
    if (process.platform !== "win32") {
      const link = path.join(dir, "link.g.vcf.gz");
      await symlink(gvcf, link);
      checked.length = 0;
      const linkState = await fileStateValues({ fieldValues: { vcf_path: link } }, dir, checker);
      assert.equal(linkState["vcf_path.isGvcf"], "false");
      assert.equal(linkState["vcf_path.isBgzf"], "false");
      assert.deepEqual(checked, [gvcf]);
    }

    // Local inspection performs one guarded open for both isGvcf and isBgzf (no second open).
    let openCount = 0;
    setNoRecallOpenerForTest(async (filePath, flags) => {
      openCount += 1;
      return open(filePath, flags);
    });
    const localState = await fileStateValues({ fieldValues: { vcf_path: gvcf } }, dir, async () => false);
    assert.equal(localState["vcf_path.isGvcf"], "true");
    assert.equal(localState["vcf_path.isBgzf"], "true");
    assert.equal(openCount, 1);

    // Mid-read EDEADLK degrades cleanly without throwing.
    setNoRecallOpenerForTest(async (filePath, flags) => {
      const realHandle = await open(filePath, flags);
      return {
        stat: (opts) => realHandle.stat(opts),
        read: async () => {
          throw Object.assign(new Error("dataless read refused"), { code: "EDEADLK" });
        },
        close: () => realHandle.close(),
      };
    });
    const deadlkState = await fileStateValues({ fieldValues: { vcf_path: gvcf } }, dir, async () => false);
    assert.equal(deadlkState["vcf_path.isGvcf"], "false");
    assert.equal(deadlkState["vcf_path.isBgzf"], "false");
  } finally {
    setNoRecallOpenerForTest(undefined);
    await rm(dir, { recursive: true, force: true });
  }
});
