import assert from "node:assert/strict";
import test from "node:test";
import { sharedDna, sharedDnaPeople } from "../src/jobs/shared-dna.ts";
import type { Library, Person } from "../src/library.ts";
import { fileLinkSlug, syncRouteEntities } from "../src/router.ts";
import { linkedFieldDrafts, sharedDnaHref } from "../src/tasks/multi-person.ts";
import { recipeErrors } from "../src/tools/recipes.ts";

const segments = [
  "chromosome\tstart\tend\tlength_mb\tfull\thalf\tmismatch\tlength_cm",
  "chr2\t1000001\t9000000\t8.0\t300\t100\t1\t9.5",
  "chr1\t50000001\t70000000\t20.0\t700\t250\t0\t22.25",
  "chr1\t1\t7000000\t7.0\t200\t80\t2\t8.0",
].join("\n");
const summary = {
  segment_total_mb: 35,
  segment_total_cm: 39.75,
  cm_model: "linear",
  build: "hg38",
  chromosome_lengths: { chr1: 248956422, chr2: 242193529, chr3: 198295559 },
  full_matches: 1200,
  half_matches: 430,
  mismatches: 3,
  unknown_sites: 12,
  chromato_style: { per_chromosome_mb: { chr1: 30, chr2: 8, chr3: null }, total_mb: 38 },
  thresholds: { min_snps: 100, min_mb: 6, min_cm: null, block_size: 400000, max_gap: 500000 },
  inputs: [
    { input: "/fixture/ada.txt", type: "microarray" },
    { input: "/elsewhere/ben.vcf.gz", type: "vcf" },
  ],
};

test("#2163: saved segments are ordered by length and totalled for each compared chromosome", () => {
  const result = sharedDna({ segments, summary });
  assert.ok(result);
  assert.deepEqual(
    result.segments.map(({ chromosome, cm, positions }) => [chromosome, cm, positions]),
    [
      ["chr1", 22.25, 950],
      ["chr2", 9.5, 401],
      ["chr1", 8, 282],
    ]
  );
  // chr3 had no usable evidence, which is not the same as sharing nothing.
  assert.deepEqual(
    result.chromosomes.map(({ name, compared, cm, segments: own }) => [name, compared, cm, own.length]),
    [
      ["chr1", true, 30.25, 2],
      ["chr2", true, 9.5, 1],
      ["chr3", false, 0, 0],
    ]
  );
  assert.equal(result.called, 1633);
  assert.equal(result.cm, 39.75);
  assert.equal(result.limits.cm, undefined);
});

test("#2163: a damaged table or summary shows no figures; a summary without chromosome lengths has no chart", () => {
  assert.equal(sharedDna({ segments: "chromosome\tstart\n1\t2", summary }), undefined);
  assert.equal(sharedDna({ segments }), undefined);
  assert.equal(sharedDna({ segments, summary: { ...summary, segment_total_cm: "39" } }), undefined);
  const older = sharedDna({ segments, summary: { ...summary, chromosome_lengths: undefined } });
  assert.deepEqual([older?.chromosomes, older?.segments.length], [[], 3]);
});

const file = (id: string, tag: string) => {
  const name = `${id}.${tag === "VCF" ? "vcf.gz" : tag === "CRAM" ? "cram" : "txt"}`;
  return { id, name, tag, path: `/fixture/${name}`, size_gb: 1, status: "ready" as const };
};
const person = (id: string, ...files: Person["files"]): Person => ({ id, name: id, files });

test("#2163: compared files name their Library owner only when exactly one person has the file", () => {
  const ada = person("ada", file("ada", "RAW"));
  assert.deepEqual(
    sharedDnaPeople([{ path: "/fixture/ada.txt" }, { path: "/elsewhere/ben.vcf.gz" }, {}], [ada]).map(
      (owner) => owner?.id
    ),
    ["ada", undefined, undefined]
  );
  assert.deepEqual(sharedDnaPeople([{ path: "/fixture/ada.txt" }], [ada, { ...ada, id: "copy" }]), [undefined]);
});

test("#2163: a shared DNA link prefers two microarray files and otherwise each person's VCF", (t) => {
  t.after(() => syncRouteEntities([], []));
  const ada = person("ada", file("ada-chip", "RAW"), file("ada-calls", "VCF"));
  const ben = person("ben", file("ben-chip", "RAW"));
  const cam = person("cam", file("cam-calls", "VCF"));
  const dee = person("dee", file("dee-reads", "CRAM"));
  const people = [ada, ben, cam, dee];
  syncRouteEntities(people, []);
  const linked = (...pair: Person[]) => {
    const href = sharedDnaHref(pair);
    return href && new URL(href, "http://127.0.0.1").searchParams.getAll("source");
  };
  const slugs = (...ids: string[]) =>
    ids.map((id) => fileLinkSlug(people.flatMap(({ files }) => files).find((entry) => entry.id === id) ?? id));
  assert.deepEqual(linked(ada, ben), slugs("ada-chip", "ben-chip"));
  assert.deepEqual(linked(ada, cam), slugs("ada-calls", "cam-calls"));
  assert.deepEqual(linked(ben, cam), slugs("ben-chip", "cam-calls"));
  assert.equal(linked(ada, dee), undefined);
  assert.equal(linked(ada, ada), undefined);

  const library: Library = { people, unassigned: [], unlisted: [] };
  assert.deepEqual(linkedFieldDrafts("qc/segments", library, ["ben-chip", "cam-calls"]).drafts, {
    input: "/fixture/ben-chip.txt",
    input2: "/fixture/cam-calls.vcf.gz",
  });
});

test("#2163: a VCF needs a marker panel, two microarray files don't, and one file can't be both people", () => {
  const errors = (drafts: Record<string, string>) =>
    Object.keys(recipeErrors("qc/segments", "shared-dna", { properties: {} }, drafts));
  assert.deepEqual(errors({ input: "/a.txt", input2: "/b.zip" }), []);
  assert.deepEqual(errors({ input: "/a.txt", input2: "/b.vcf.gz" }), ["sites"]);
  assert.deepEqual(errors({ input: "/a.txt", input2: "/b.vcf.gz", sites: "/panel.vcf.gz" }), []);
  assert.deepEqual(errors({ input: "/a.txt", input2: "/a.txt" }), ["input2"]);
});
