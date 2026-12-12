import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile, Library, Person } from "../src/library.ts";
import { activeLocale, setLocale } from "../src/locale.ts";
import { fileLinkSlug, setUseNamesInLinks, syncRouteEntities } from "../src/router.ts";
import { linkedFieldDrafts, multiPersonActions } from "../src/tasks/multi-person.ts";
import { taskHref } from "../src/tasks/routes.ts";

function makeFile(overrides: Partial<GenomeFile> & Pick<GenomeFile, "id" | "tag">): GenomeFile {
  const ext =
    overrides.tag === "DFASTA"
      ? "dfna.gz"
      : overrides.tag === "VCF"
        ? "vcf.gz"
        : overrides.tag === "GVCF"
          ? "g.vcf.gz"
          : overrides.tag === "RAW"
            ? "txt"
            : overrides.tag.toLowerCase();
  const name = overrides.name ?? `${overrides.id}.${ext}`;
  return {
    name,
    location: `/fixture/${name}`,
    size_gb: 1,
    status: "ready",
    ...overrides,
  };
}

function makePerson(id: string, name: string, files: GenomeFile[], relationship?: string): Person {
  return { id, name, files, relationship };
}

test("#2301: multiPersonActions returns fitting shared task links for 2+ selected people", (t) => {
  const previousLocale = activeLocale();
  t.after(() => {
    setLocale(previousLocale);
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  setLocale("en");
  setUseNamesInLinks(true);

  const gordon = makePerson(
    "p-gordon",
    "Gordon",
    [
      makeFile({ id: "f-gordon-cram", tag: "CRAM", readiness: { index: "present", coordinate_sorted: true } }),
      makeFile({ id: "f-gordon-vcf", tag: "VCF" }),
    ],
    "self"
  );
  const helen = makePerson("p-helen", "Helen", [makeFile({ id: "f-helen-vcf", tag: "VCF" })], "mother of Gordon");
  const alex = makePerson("p-alex", "Alex", [makeFile({ id: "f-alex-vcf", tag: "VCF" })], "father of Gordon");
  const zoe = makePerson(
    "p-zoe",
    "Zoe",
    [makeFile({ id: "f-zoe-bam", tag: "BAM", readiness: { index: "present", coordinate_sorted: true } })],
    "cousin"
  );
  const empty = makePerson("p-empty", "Empty", []);
  const unindexed = makePerson("p-unindexed", "Unindexed", [
    makeFile({ id: "f-unindexed-bam", tag: "BAM", readiness: { index: "missing", coordinate_sorted: true } }),
  ]);

  syncRouteEntities([gordon, helen, alex, zoe, empty, unindexed], []);

  assert.deepEqual(multiPersonActions([]), []);
  assert.deepEqual(multiPersonActions([gordon]), []);
  assert.deepEqual(multiPersonActions([empty, empty]), []);

  // 3 people where Gordon has both CRAM and VCF, Helen and Alex have VCFs:
  // - Relatives prefers Gordon's indexed CRAM + Helen/Alex VCFs.
  // - Trio picks homogeneous VCFs for all three so vcf/trio doesn't mix alignments and variants.
  const trioActions = multiPersonActions([gordon, helen, alex]);
  assert.deepEqual(
    trioActions.map(({ key }) => key),
    ["relatives", "trio"]
  );
  const relateUrl = new URL(trioActions[0].href, "http://127.0.0.1");
  assert.equal(relateUrl.pathname, "/next/task/relatives");
  assert.deepEqual(relateUrl.searchParams.getAll("source"), [
    fileLinkSlug(gordon.files[0]),
    fileLinkSlug(helen.files[0]),
    fileLinkSlug(alex.files[0]),
  ]);

  const trioUrl = new URL(trioActions[1].href, "http://127.0.0.1");
  assert.equal(trioUrl.pathname, "/next/task/trio");
  assert.deepEqual(trioUrl.searchParams.getAll("source"), [
    fileLinkSlug(gordon.files[1]),
    fileLinkSlug(helen.files[0]),
    fileLinkSlug(alex.files[0]),
  ]);

  // 4 people offers relatives (all 4) and omits 2–3 person tasks.
  const fourActions = multiPersonActions([gordon, helen, alex, zoe]);
  assert.deepEqual(
    fourActions.map(({ key }) => key),
    ["relatives"]
  );
  assert.equal(new URL(fourActions[0].href, "http://127.0.0.1").searchParams.getAll("source").length, 4);

  // Unindexed BAM is skipped for relatives (needs indexed reads) but still allowed for trio.
  const withUnindexed = multiPersonActions([gordon, unindexed]);
  assert.deepEqual(
    withUnindexed.map(({ key }) => key),
    ["trio"]
  );

  // Privacy mode strips names from ?source= links automatically.
  setUseNamesInLinks(false);
  const opaqueHref = taskHref("relatives", { sources: [gordon.files[0], helen.files[0]] });
  assert.doesNotMatch(opaqueHref, /gordon|helen|cram|vcf/i);
});

test("#2301: multiPersonActions offers dFASTA compare, dFASTA phase and microarray compare when files match", (t) => {
  t.after(() => syncRouteEntities([], []));
  const a = makePerson("p-a", "Ada", [makeFile({ id: "f-a-dfna", tag: "DFASTA" })]);
  const b = makePerson("p-b", "Ben", [makeFile({ id: "f-b-dfna", tag: "DFASTA" })]);
  const c = makePerson("p-c", "Cam", [makeFile({ id: "f-c-raw", tag: "RAW" })]);
  const d = makePerson("p-d", "Dee", [makeFile({ id: "f-d-raw", tag: "RAW" })]);
  syncRouteEntities([a, b, c, d], []);

  const dfastaPair = multiPersonActions([a, b]);
  assert.deepEqual(
    dfastaPair.map(({ key }) => key),
    ["relatives", "dfasta-compare", "dfasta-phase"]
  );
  const compareUrl = new URL(dfastaPair[1].href, "http://127.0.0.1");
  assert.equal(compareUrl.pathname, "/next/task/dfasta");
  assert.equal(compareUrl.searchParams.get("tool"), "dfasta-compare");
  assert.deepEqual(compareUrl.searchParams.getAll("source"), [fileLinkSlug(a.files[0]), fileLinkSlug(b.files[0])]);

  // RAW + dFASTA puts the dFASTA file first for raw/compare.
  const mixedPair = multiPersonActions([c, a]);
  assert.deepEqual(
    mixedPair.map(({ key }) => key),
    ["dfasta-compare"]
  );
  const mixedUrl = new URL(mixedPair[0].href, "http://127.0.0.1");
  assert.deepEqual(mixedUrl.searchParams.getAll("source"), [fileLinkSlug(a.files[0]), fileLinkSlug(c.files[0])]);

  // RAW + RAW offers Compare microarray files only.
  const rawPair = multiPersonActions([c, d]);
  assert.deepEqual(
    rawPair.map(({ key }) => key),
    ["compare-raw"]
  );
  const rawUrl = new URL(rawPair[0].href, "http://127.0.0.1");
  assert.equal(rawUrl.pathname, "/next/task/raw-data");
  assert.equal(rawUrl.searchParams.get("tool"), "compare-raw");
});

test("#2301: linkedFieldDrafts assigns trio roles by relationship metadata and falls back to selection order", () => {
  const child = makePerson("p-child", "Gordon", [
    makeFile({ id: "f-child-vcf", tag: "VCF" }),
    makeFile({ id: "f-child-dfna", tag: "DFASTA" }),
  ]);
  const mother = makePerson(
    "p-mom",
    "Helen",
    [makeFile({ id: "f-mom-vcf", tag: "VCF" }), makeFile({ id: "f-mom-dfna", tag: "DFASTA" })],
    "mother of Gordon"
  );
  const father = makePerson(
    "p-dad",
    "Alex",
    [makeFile({ id: "f-dad-vcf", tag: "VCF" }), makeFile({ id: "f-dad-dfna", tag: "DFASTA" })],
    "father of Gordon"
  );
  const other1 = makePerson("p-1", "Ada", [makeFile({ id: "f-1-vcf", tag: "VCF" })]);
  const other2 = makePerson("p-2", "Ben", [makeFile({ id: "f-2-vcf", tag: "VCF" })]);
  const other3 = makePerson("p-3", "Cam", [makeFile({ id: "f-3-vcf", tag: "VCF" })]);
  const rawPerson = makePerson("p-raw", "Kit", [makeFile({ id: "f-raw", tag: "RAW" })]);
  const library: Library = {
    people: [child, mother, father, other1, other2, other3, rawPerson],
    unassigned: [],
    unlisted: [],
  };

  // Even when parents are passed before the child, roles map accurately.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-mom-vcf", "f-dad-vcf", "f-child-vcf"]), {
    proband: "/fixture/f-child-vcf.vcf.gz",
    mother: "/fixture/f-mom-vcf.vcf.gz",
    father: "/fixture/f-dad-vcf.vcf.gz",
  });

  // Same smart role assignment for dFASTA trio phasing.
  assert.deepEqual(linkedFieldDrafts("raw/phase", library, ["f-dad-dfna", "f-child-dfna", "f-mom-dfna"]), {
    input: "/fixture/f-child-dfna.dfna.gz",
    mother: "/fixture/f-mom-dfna.dfna.gz",
    father: "/fixture/f-dad-dfna.dfna.gz",
  });

  // Without relationship metadata, falls back cleanly to selection order.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-1-vcf", "f-2-vcf", "f-3-vcf"]), {
    proband: "/fixture/f-1-vcf.vcf.gz",
    mother: "/fixture/f-2-vcf.vcf.gz",
    father: "/fixture/f-3-vcf.vcf.gz",
  });

  // raw/compare orders dFASTA first when mixed with a microarray RAW file.
  assert.deepEqual(linkedFieldDrafts("raw/compare", library, ["f-raw", "f-child-dfna"]), {
    input: "/fixture/f-child-dfna.dfna.gz",
    input2: "/fixture/f-raw.txt",
  });

  // microarray/compare prefills input and input2.
  const raw2 = makePerson("p-raw2", "Kit2", [makeFile({ id: "f-raw2", tag: "RAW" })]);
  assert.deepEqual(
    linkedFieldDrafts("microarray/compare", { ...library, people: [...library.people, raw2] }, ["f-raw", "f-raw2"]),
    {
      input: "/fixture/f-raw.txt",
      input2: "/fixture/f-raw2.txt",
    }
  );
});
