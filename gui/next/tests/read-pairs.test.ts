import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import type { GenomeFile } from "../src/library.ts";
import { genomeGroups, onlineOnlyReason } from "../src/routes/library/model.ts";
import { fastqReadName } from "../src/routes/library/read-names.ts";
import { parentPath, readGroups } from "../src/routes/library/read-pairs.ts";

const entry = (name: string, folder = "/samples/input/") => ({ name, path: `${folder}${name}` });
const group = (files: ReturnType<typeof entry>[]) => readGroups(files, ({ path }) => parentPath(path));

for (const [r1, r2, label] of [
  ["sample_R1.fq.bgz", "sample_R2.fq.bgz", "sample_R1/R2.fq.bgz"],
  ["sample_1.fastq", "sample_2.fastq", "sample_1/2.fastq"],
  ["sample.1.fq.gz", "sample.2.fq.gz", "sample.1/2.fq.gz"],
  ["sample_L001_R1_001.fastq.gz", "sample_L001_R2_001.fastq.gz", "sample_L001_R1/R2_001.fastq.gz"],
  ["sample.R1", "sample.R2", "sample.R1/R2"],
] as const) {
  test(`FASTQ mates with matching stems group in R1/R2 order: ${label}`, () => {
    const files = [entry(r2), entry(r1)];
    assert.deepEqual(group(files), [{ name: label, files: [files[1], files[0]] }]);
  });
}

test("FASTQ mates retain a matching postprocessing suffix", () => {
  const files = [entry("sample_read1.trimmed.fq.gz"), entry("sample_read2.trimmed.fq.gz")];
  assert.deepEqual(group(files), [{ name: "sample_read1/read2.trimmed.fq.gz", files }]);
  const trimmed = [entry("sample_R1_val_1.fq.gz"), entry("sample_R2_val_2.fq.gz")];
  assert.deepEqual(group(trimmed), [{ name: "sample_R1/R2_val_1/2.fq.gz", files: trimmed }]);
});

test("FASTQ grouping leaves competing or mismatched names separate", () => {
  for (const files of [
    [entry("sample.1.fq.gz"), entry("sample.2.fq.gz", "/other/input/")],
    [entry("sample_12.fq"), entry("sample_22.fq"), entry("chr1.fq"), entry("chr2.fq")],
    [entry("sample_A_1.fq"), entry("sample_a_2.fq"), entry("sample-A-2.fq")],
    [entry("sample_R1_001.fq.gz"), entry("sample_R2_002.fq.gz"), entry("sample_R2_001.fq")],
    [entry("sample_R1_val_1.fq.gz"), entry("sample_R2_val_1.fq.gz")],
    [entry("sample_R1.fq"), entry("sample_r1.fq"), entry("sample_R2.fq")],
  ]) {
    assert.deepEqual(
      group(files),
      files.map((file) => ({ name: file.name, files: [file] }))
    );
  }
});

test("numeric repeats count case variants as competitors without merging differently cased samples", () => {
  const first = entry("s_1_val_1.fq");
  const second = entry("s_2_val_2.fq");
  const competitor = entry("S_1_val_2.fq");
  for (const files of [
    [first, second, competitor],
    [competitor, second, first],
    [first, entry("S_2_val_2.fq")],
  ]) {
    assert.deepEqual(
      group(files).map(({ files }) => files),
      files.map((file) => [file])
    );
  }
  const literal = entry("s_1_val_2.fq");
  assert.deepEqual(
    group([first, second, literal]).map(({ files }) => files),
    [[first, literal], [second]]
  );
});

test("Library groups by selection root and folder when no full path is known", () => {
  const file = (name: string, root: string): GenomeFile => ({
    id: name,
    name,
    path: name,
    tag: "FASTQ",
    size_gb: 0.1,
    status: "ready",
    selection: { root, path: `fastq/${name}`, file_version: name },
  });
  const first = file("sample.1.fq.gz", "root1");
  const second = file("sample.2.fq.gz", "root2");
  assert.equal(genomeGroups([first, second]).length, 2);
  assert.equal(genomeGroups([file("s_1_val_1.fq", "root1"), file("s_2_val_2.fq", "root2")]).length, 2);
  const sameRoot = file(second.name, "root1");
  assert.deepEqual(genomeGroups([first, sameRoot]), [{ name: "sample.1/2.fq.gz", files: [first, sameRoot] }]);
});

test("#2253: onlineOnlyReason names only the online-only members of a paired FASTQ or file group", () => {
  const makeFastq = (name: string, status: GenomeFile["status"]): GenomeFile => ({
    id: name,
    name,
    path: `/samples/input/${name}`,
    tag: "FASTQ",
    size_gb: 0.1,
    status,
  });

  const localR1 = makeFastq("sample_R1.fq.gz", "ready");
  const cloudR2 = makeFastq("sample_R2.fq.gz", "online_only");
  const [group] = genomeGroups([localR1, cloudR2]);
  assert.ok(group);
  assert.equal(group.name, "sample_R1/R2.fq.gz");
  assert.equal(onlineOnlyReason(group.files), "Make sample_R2.fq.gz available on this device first.");

  const cloudR1 = makeFastq("sample_R1.fq.gz", "online_only");
  assert.equal(
    onlineOnlyReason([cloudR1, cloudR2]),
    "Make sample_R1.fq.gz and sample_R2.fq.gz available on this device first."
  );

  const localR2 = makeFastq("sample_R2.fq.gz", "ready");
  assert.equal(onlineOnlyReason([localR1, localR2]), undefined);
});

const names = JSON.parse(
  readFileSync(new URL("../../../tests/fixtures/read_set/names.json", import.meta.url), "utf8")
) as { path: string; role: string; family: string; extension: string }[];
const nameSets = JSON.parse(
  readFileSync(new URL("../../../tests/fixtures/read_set/name_sets.json", import.meta.url), "utf8")
) as { name: string; files: string[]; pairs: [number, number][] }[];
for (const a of names.filter((item) => item.role === "r1")) {
  for (const b of names.filter((item) => item.role === "r2")) {
    test(`shared read families group ${a.path} with ${b.path}`, () => {
      const files = [entry(a.path), entry(b.path)];
      const paired = a.family === b.family && a.extension === b.extension;
      assert.deepEqual(
        group(files).map((item) => item.files),
        paired ? [files] : files.map((file) => [file])
      );
    });
  }
}
for (const set of nameSets) {
  test(`shared read set grouping: ${set.name}`, () => {
    const files = set.files.map((path) => entry(path.slice(path.lastIndexOf("/") + 1), parentPath(path)));
    for (const inventory of [files, [...files].reverse()]) {
      const groups = group(inventory);
      assert.deepEqual(
        groups
          .flatMap(({ files: members }) => (members.length === 2 ? [members.map((f) => files.indexOf(f))] : []))
          .sort(),
        set.pairs
      );
      assert.deepEqual(
        groups.flatMap((g) => g.files.map((f) => files.indexOf(f))).sort(),
        files.map((_, i) => i)
      );
    }
  });
}
test("numeric repeats show both mate digits only for the repeated pair", () => {
  const first = entry("Sample_1_001_val_1.fq.gz");
  const second = entry("Sample_2_001_val_2.fq.gz");
  assert.deepEqual(group([second, first]), [
    { name: "Sample_1/2_001_val_1/2.fq.gz", files: [first, second], numericRepeat: true },
  ]);
  assert.equal(group([first, entry("Sample_1_001_val_2.fq.gz")])[0]?.name, "Sample_1_001_val_1/2.fq.gz");
});

test("paired labels retain original case and optional Trim Galore chunks", () => {
  const files = [entry("Sample_S1_L001_R1_001_val_1.fq.gz"), entry("Sample_S1_L001_R2_001_val_2.fq.gz")];
  assert.deepEqual(group(files), [{ name: "Sample_S1_L001_R1/R2_001_val_1/2.fq.gz", files }]);
});

for (const item of names.filter((item) => !["alignment", "pacbio_reads"].includes(item.role))) {
  test(`shared read name observation: ${item.path}`, () => {
    const read = fastqReadName(item.path);
    if (item.role === "unlabelled") assert.equal(read, undefined);
    else {
      assert.equal(`r${read?.side}`, item.role);
      assert.equal(read?.family.toLowerCase(), item.family);
      assert.equal(read?.extension, item.extension);
    }
  });
}
