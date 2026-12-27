import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile, Library, Person } from "../src/library.ts";
import { activeLocale, setLocale } from "../src/locale.ts";
import { fileLinkSlug, setUseNamesInLinks, syncRouteEntities } from "../src/router.ts";
import { linkedFieldDrafts, multiPersonActions } from "../src/tasks/multi-person.ts";
import { taskHref } from "../src/tasks/routes.ts";

function makeFile(overrides: Partial<GenomeFile> & Pick<GenomeFile, "id" | "tag">): GenomeFile {
  const ext =
    overrides.tag === "CFASTA"
      ? "cfa.gz"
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
  const [relateAction, trioAction] = trioActions;
  const [gordonCram, gordonVcf] = gordon.files;
  const [helenVcf] = helen.files;
  const [alexVcf] = alex.files;
  assert.ok(relateAction && trioAction && gordonCram && gordonVcf && helenVcf && alexVcf);
  const relateUrl = new URL(relateAction.href, "http://127.0.0.1");
  assert.equal(relateUrl.pathname, "/next/task/relatives");
  assert.deepEqual(relateUrl.searchParams.getAll("source"), [
    fileLinkSlug(gordonCram),
    fileLinkSlug(helenVcf),
    fileLinkSlug(alexVcf),
  ]);

  const trioUrl = new URL(trioAction.href, "http://127.0.0.1");
  assert.equal(trioUrl.pathname, "/next/task/trio");
  assert.deepEqual(trioUrl.searchParams.getAll("source"), [
    fileLinkSlug(gordonVcf),
    fileLinkSlug(helenVcf),
    fileLinkSlug(alexVcf),
  ]);

  // 4 people offers relatives (all 4) and omits 2–3 person tasks.
  const fourActions = multiPersonActions([gordon, helen, alex, zoe]);
  assert.deepEqual(
    fourActions.map(({ key }) => key),
    ["relatives"]
  );
  const [fourAction] = fourActions;
  assert.ok(fourAction);
  assert.equal(new URL(fourAction.href, "http://127.0.0.1").searchParams.getAll("source").length, 4);

  // Unindexed BAM is skipped for relatives (needs indexed reads) but still allowed for trio.
  const withUnindexed = multiPersonActions([gordon, unindexed]);
  assert.deepEqual(
    withUnindexed.map(({ key }) => key),
    ["trio"]
  );

  // Mixed BAM-only + 2 VCF-only people never offers vcf/trio (CLI rejects mixed alignment+variant trios).
  const mixedTrio = multiPersonActions([zoe, helen, alex]);
  assert.deepEqual(
    mixedTrio.map(({ key }) => key),
    ["relatives"]
  );
  // Mixed 2-person BAM-only + VCF-only also omits vcf/trio, while same-class 2-person selections keep it.
  assert.deepEqual(
    multiPersonActions([zoe, helen]).map(({ key }) => key),
    ["relatives"]
  );
  assert.deepEqual(
    multiPersonActions([helen, alex]).map(({ key }) => key),
    ["relatives", "shared-dna", "trio"]
  );
  assert.deepEqual(
    multiPersonActions([gordon, zoe]).map(({ key }) => key),
    ["relatives", "trio"]
  );

  // Every selected person must have a compatible file: a 3rd person with no files blocks 2-source links.
  assert.deepEqual(multiPersonActions([helen, alex, empty]), []);

  // Privacy mode strips names from ?source= links automatically.
  setUseNamesInLinks(false);
  const opaqueHref = taskHref("relatives", { sources: [gordonCram, helenVcf] });
  assert.doesNotMatch(opaqueHref, /gordon|helen|cram|vcf/i);
});

test("#2301: multiPersonActions offers cFASTA compare, cFASTA phase and microarray compare when files match", (t) => {
  t.after(() => syncRouteEntities([], []));
  const aFile = makeFile({ id: "f-a-cfa", tag: "CFASTA" });
  const bFile = makeFile({ id: "f-b-cfa", tag: "CFASTA" });
  const cFile = makeFile({ id: "f-c-raw", tag: "RAW" });
  const dFile = makeFile({ id: "f-d-raw", tag: "RAW" });
  const a = makePerson("p-a", "Ada", [aFile]);
  const b = makePerson("p-b", "Ben", [bFile]);
  const c = makePerson("p-c", "Cam", [cFile]);
  const d = makePerson("p-d", "Dee", [dFile]);
  const empty = makePerson("p-empty", "Empty", []);
  syncRouteEntities([a, b, c, d, empty], []);

  const cfastaPair = multiPersonActions([a, b]);
  assert.deepEqual(
    cfastaPair.map(({ key }) => key),
    ["relatives", "cfasta-compare", "cfasta-phase"]
  );
  const cfastaCompare = cfastaPair[1];
  assert.ok(cfastaCompare);
  const compareUrl = new URL(cfastaCompare.href, "http://127.0.0.1");
  assert.equal(compareUrl.pathname, "/next/task/cfasta");
  assert.equal(compareUrl.searchParams.get("tool"), "cfasta-compare");
  assert.deepEqual(compareUrl.searchParams.getAll("source"), [fileLinkSlug(aFile), fileLinkSlug(bFile)]);

  // 2 cFASTA people + 1 empty person must NOT silently offer relatedness or phasing with only 2 sources.
  assert.deepEqual(multiPersonActions([a, b, empty]), []);

  // RAW + cFASTA puts the cFASTA file first for consensus/compare.
  const mixedPair = multiPersonActions([c, a]);
  assert.deepEqual(
    mixedPair.map(({ key }) => key),
    ["cfasta-compare"]
  );
  const [mixedAction] = mixedPair;
  assert.ok(mixedAction);
  const mixedUrl = new URL(mixedAction.href, "http://127.0.0.1");
  assert.deepEqual(mixedUrl.searchParams.getAll("source"), [fileLinkSlug(aFile), fileLinkSlug(cFile)]);

  // RAW + RAW offers the comparisons that read microarray files.
  const rawPair = multiPersonActions([c, d]);
  assert.deepEqual(
    rawPair.map(({ key }) => key),
    ["shared-dna", "compare-raw"]
  );
  const rawAction = rawPair[1];
  assert.ok(rawAction);
  const rawUrl = new URL(rawAction.href, "http://127.0.0.1");
  assert.equal(rawUrl.pathname, "/next/task/raw-data");
  assert.equal(rawUrl.searchParams.get("tool"), "compare-raw");
});

test("#2301: linkedFieldDrafts assigns trio roles by relationship metadata and falls back to selection order", () => {
  const child = makePerson("p-child", "Gordon", [
    makeFile({ id: "f-child-vcf", tag: "VCF" }),
    makeFile({ id: "f-child-cfa", tag: "CFASTA" }),
  ]);
  const mother = makePerson(
    "p-mom",
    "Helen",
    [makeFile({ id: "f-mom-vcf", tag: "VCF" }), makeFile({ id: "f-mom-cfa", tag: "CFASTA" })],
    "mother of Gordon"
  );
  const father = makePerson(
    "p-dad",
    "Alex",
    [makeFile({ id: "f-dad-vcf", tag: "VCF" }), makeFile({ id: "f-dad-cfa", tag: "CFASTA" })],
    "father of Gordon"
  );
  const other1 = makePerson("p-1", "Ada", [
    makeFile({ id: "f-1-vcf", tag: "VCF" }),
    makeFile({ id: "f-1-cfa", tag: "CFASTA" }),
  ]);
  const other2 = makePerson("p-2", "Ben", [
    makeFile({ id: "f-2-vcf", tag: "VCF" }),
    makeFile({ id: "f-2-cfa", tag: "CFASTA" }),
  ]);
  const other3 = makePerson("p-3", "Cam", [
    makeFile({ id: "f-3-vcf", tag: "VCF" }),
    makeFile({ id: "f-3-cfa", tag: "CFASTA" }),
  ]);
  const rawPerson = makePerson("p-raw", "Kit", [makeFile({ id: "f-raw", tag: "RAW" })]);
  const library: Library = {
    people: [child, mother, father, other1, other2, other3, rawPerson],
    unassigned: [],
    unlisted: [],
  };

  // Even when parents are passed before the child, roles map accurately.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-mom-vcf", "f-dad-vcf", "f-child-vcf"]), {
    drafts: {
      proband: "/fixture/f-child-vcf.vcf.gz",
      mother: "/fixture/f-mom-vcf.vcf.gz",
      father: "/fixture/f-dad-vcf.vcf.gz",
    },
    needsReview: false,
    reviewReason: undefined,
  });

  // Same smart role assignment for cFASTA trio phasing.
  assert.deepEqual(linkedFieldDrafts("consensus/phase", library, ["f-dad-cfa", "f-child-cfa", "f-mom-cfa"]), {
    drafts: {
      input: "/fixture/f-child-cfa.cfa.gz",
      mother: "/fixture/f-mom-cfa.cfa.gz",
      father: "/fixture/f-dad-cfa.cfa.gz",
    },
    needsReview: false,
    reviewReason: undefined,
  });

  // Without relationship metadata, falls back cleanly to selection order.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-3-vcf", "f-1-vcf", "f-2-vcf"]), {
    drafts: {
      proband: "/fixture/f-3-vcf.vcf.gz",
      mother: "/fixture/f-1-vcf.vcf.gz",
      father: "/fixture/f-2-vcf.vcf.gz",
    },
    needsReview: false,
    reviewReason: undefined,
  });

  // consensus/compare orders cFASTA first when mixed with a microarray RAW file.
  assert.deepEqual(linkedFieldDrafts("consensus/compare", library, ["f-raw", "f-child-cfa"]), {
    drafts: {
      input: "/fixture/f-child-cfa.cfa.gz",
      input2: "/fixture/f-raw.txt",
    },
    needsReview: false,
    reviewReason: undefined,
  });

  // microarray/compare prefills input and input2.
  const raw2 = makePerson("p-raw2", "Kit2", [makeFile({ id: "f-raw2", tag: "RAW" })]);
  assert.deepEqual(
    linkedFieldDrafts("microarray/compare", { ...library, people: [...library.people, raw2] }, ["f-raw", "f-raw2"]),
    {
      drafts: {
        input: "/fixture/f-raw.txt",
        input2: "/fixture/f-raw2.txt",
      },
      needsReview: false,
      reviewReason: undefined,
    }
  );
});

test("#2301: stale or incompatible links never promote mother to child or father to mother", () => {
  const ada = makePerson("p-1", "Ada", [
    makeFile({ id: "f-1-vcf", tag: "VCF" }),
    makeFile({ id: "f-1-cfa", tag: "CFASTA" }),
  ]);
  const ben = makePerson("p-2", "Ben", [
    makeFile({ id: "f-2-vcf", tag: "VCF" }),
    makeFile({ id: "f-2-cfa", tag: "CFASTA" }),
  ]);
  const cam = makePerson("p-3", "Cam", [
    makeFile({ id: "f-3-vcf", tag: "VCF" }),
    makeFile({ id: "f-3-cfa", tag: "CFASTA" }),
  ]);
  const kit = makePerson("p-kit", "Kit", [makeFile({ id: "f-kit", tag: "RAW" })]);
  const selfChild = makePerson(
    "p-self",
    "Maya",
    [makeFile({ id: "f-self-vcf", tag: "VCF" }), makeFile({ id: "f-self-cfa", tag: "CFASTA" })],
    "self"
  );
  const momOfGordon = makePerson("p-mom", "Helen", [makeFile({ id: "f-mom-cfa", tag: "CFASTA" })], "mother of Gordon");
  const dadOfGordon = makePerson("p-dad", "Alex", [makeFile({ id: "f-dad-cfa", tag: "CFASTA" })], "father of Gordon");
  const library: Library = { people: [ada, ben, cam, kit, momOfGordon, dadOfGordon], unassigned: [], unlisted: [] };
  const libraryWithSelf: Library = { ...library, people: [...library.people, selfChild] };

  // Unlabeled consensus/phase and vcf/trio with a missing source leave all unlabeled roles blank (no positional fallback).
  assert.deepEqual(linkedFieldDrafts("consensus/phase", library, ["f-deleted", "f-2-cfa", "f-3-cfa"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "unavailable",
  });
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-deleted", "f-2-vcf", "f-3-vcf"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "unavailable",
  });

  // Incompatible file in any slot (VCF for consensus/phase, RAW for vcf/trio) leaves unlabeled roles blank.
  assert.deepEqual(linkedFieldDrafts("consensus/phase", library, ["f-1-vcf", "f-2-cfa", "f-3-cfa"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "unavailable",
  });
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-kit", "f-2-vcf", "f-3-vcf"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "unavailable",
  });

  // Opening the same link (unlabeled mother, labeled self child, unlabeled father) before and after removing the child:
  // with all three present, self resolves roles cleanly; once the child disappears, unlabeled mother is NOT promoted to child.
  const samePhaseLink = ["f-1-cfa", "f-self-cfa", "f-3-cfa"];
  assert.deepEqual(linkedFieldDrafts("consensus/phase", libraryWithSelf, samePhaseLink), {
    drafts: {
      input: "/fixture/f-self-cfa.cfa.gz",
      mother: "/fixture/f-1-cfa.cfa.gz",
      father: "/fixture/f-3-cfa.cfa.gz",
    },
    needsReview: false,
    reviewReason: undefined,
  });
  assert.deepEqual(linkedFieldDrafts("consensus/phase", library, samePhaseLink), {
    drafts: {},
    needsReview: true,
    reviewReason: "unavailable",
  });

  const sameTrioLink = ["f-1-vcf", "f-self-vcf", "f-3-vcf"];
  assert.deepEqual(linkedFieldDrafts("vcf/trio", libraryWithSelf, sameTrioLink), {
    drafts: {
      proband: "/fixture/f-self-vcf.vcf.gz",
      mother: "/fixture/f-1-vcf.vcf.gz",
      father: "/fixture/f-3-vcf.vcf.gz",
    },
    needsReview: false,
    reviewReason: undefined,
  });
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, sameTrioLink), {
    drafts: {},
    needsReview: true,
    reviewReason: "unavailable",
  });

  // Labeled family with missing child fills mother & father and leaves child blank.
  assert.deepEqual(linkedFieldDrafts("consensus/phase", library, ["f-mom-cfa", "f-dad-cfa", "f-gordon-deleted"]), {
    drafts: {
      mother: "/fixture/f-mom-cfa.cfa.gz",
      father: "/fixture/f-dad-cfa.cfa.gz",
    },
    needsReview: true,
    reviewReason: "unavailable",
  });

  // Stale first source on consensus/compare and microarray/compare does not promote slot 1 into input.
  assert.deepEqual(linkedFieldDrafts("consensus/compare", library, ["f-deleted", "f-2-cfa"]), {
    drafts: { input2: "/fixture/f-2-cfa.cfa.gz" },
    needsReview: true,
    reviewReason: "unavailable",
  });
  assert.deepEqual(linkedFieldDrafts("microarray/compare", library, ["f-deleted", "f-kit"]), {
    drafts: { input2: "/fixture/f-kit.txt" },
    needsReview: true,
    reviewReason: "unavailable",
  });
});

test("#2301: conflicting or ambiguous explicit parent relationships leave conflicting roles blank", () => {
  const alex = makePerson("p-alex", "Alex", [
    makeFile({ id: "f-alex-vcf", tag: "VCF" }),
    makeFile({ id: "f-alex-cfa", tag: "CFASTA" }),
  ]);
  const alexSelf = makePerson("p-alex-self", "Alex", [makeFile({ id: "f-alex-self-vcf", tag: "VCF" })], "self");
  const ben = makePerson("p-ben", "Ben", [makeFile({ id: "f-ben-vcf", tag: "VCF" })]);
  const sam = makePerson("p-sam", "Sam", [
    makeFile({ id: "f-sam-vcf", tag: "VCF" }),
    makeFile({ id: "f-sam-cfa", tag: "CFASTA" }),
  ]);
  const momOfAlex = makePerson(
    "p-mom-alex",
    "Helen",
    [makeFile({ id: "f-mom-alex-vcf", tag: "VCF" }), makeFile({ id: "f-mom-alex-cfa", tag: "CFASTA" })],
    "mother of Alex"
  );
  const dadOfAlex = makePerson(
    "p-dad-alex",
    "Evan",
    [makeFile({ id: "f-dad-alex-vcf", tag: "VCF" }), makeFile({ id: "f-dad-alex-cfa", tag: "CFASTA" })],
    "father of Alex"
  );
  const dadOfBen = makePerson(
    "p-dad-ben",
    "Bob",
    [makeFile({ id: "f-dad-ben-vcf", tag: "VCF" }), makeFile({ id: "f-dad-ben-cfa", tag: "CFASTA" })],
    "father of Ben"
  );
  const alexTwin = makePerson("p-alex-2", "Alex", [makeFile({ id: "f-alex2-vcf", tag: "VCF" })]);
  const library: Library = {
    people: [alex, alexSelf, ben, sam, momOfAlex, dadOfAlex, dadOfBen, alexTwin],
    unassigned: [],
    unlisted: [],
  };

  // Alex + "mother of Alex" + "father of Ben" must NOT assign Ben's father to Alex.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-alex-vcf", "f-mom-alex-vcf", "f-dad-ben-vcf"]), {
    drafts: {
      proband: "/fixture/f-alex-vcf.vcf.gz",
      mother: "/fixture/f-mom-alex-vcf.vcf.gz",
    },
    needsReview: true,
    reviewReason: "roles",
  });
  assert.deepEqual(linkedFieldDrafts("consensus/phase", library, ["f-alex-cfa", "f-mom-alex-cfa", "f-dad-ben-cfa"]), {
    drafts: {
      input: "/fixture/f-alex-cfa.cfa.gz",
      mother: "/fixture/f-mom-alex-cfa.cfa.gz",
    },
    needsReview: true,
    reviewReason: "roles",
  });

  // Conflicting parent targets when neither target child is present leaves all roles blank.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-sam-vcf", "f-mom-alex-vcf", "f-dad-ben-vcf"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "roles",
  });

  // Same-target explicit parents ("mother of Alex" + "father of Alex") with non-matching child candidate (Sam)
  // leave conflicting parent fields blank and flag review.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-sam-vcf", "f-mom-alex-vcf", "f-dad-alex-vcf"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "roles",
  });
  assert.deepEqual(linkedFieldDrafts("consensus/phase", library, ["f-sam-cfa", "f-mom-alex-cfa", "f-dad-alex-cfa"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "roles",
  });
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-sam-vcf", "f-mom-alex-vcf"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "roles",
  });

  // Explicit child role ("self") contradicting explicit parent target ("father of Ben") leaves both blank.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-alex-self-vcf", "f-ben-vcf", "f-dad-ben-vcf"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "roles",
  });

  // Ambiguous target name (two people named Alex) leaves roles blank.
  assert.deepEqual(linkedFieldDrafts("vcf/trio", library, ["f-alex-vcf", "f-alex2-vcf", "f-mom-alex-vcf"]), {
    drafts: {},
    needsReview: true,
    reviewReason: "roles",
  });
});
