import assert from "node:assert/strict";
import test from "node:test";
import { acceptsDna } from "../src/guided/dna-test.ts";
import { acceptsConversionSource } from "../src/guided/convert.ts";
import {
  buildLibrarySourceGroups,
  evaluateLibraryFile,
  fileDisplayFacts,
  findLibrarySourceByPath,
} from "../src/components/library-source-picker.ts";
import type { GenomeFile, Person } from "../src/library.ts";

function makeFile(overrides: Partial<GenomeFile> & Pick<GenomeFile, "id" | "name" | "tag">): GenomeFile {
  return {
    path: `/data/${overrides.name}`,
    size_gb: 12.4,
    status: "ready",
    ...overrides,
  };
}

const byronCram = makeFile({
  id: "byron-cram",
  name: "byron.cram",
  tag: "CRAM",
  build: "hg38",
  ref: "hs38DH",
  depth: 31.2,
  size_gb: 18.5,
});
const byronFastq = makeFile({
  id: "byron-fastq",
  name: "byron_R1.fastq.gz",
  tag: "FASTQ",
  size_gb: 24.0,
});
const kenVcf = makeFile({
  id: "ken-vcf",
  name: "ken_calls.vcf.gz",
  tag: "VCF",
  build: "hg19",
  size_gb: 1.2,
});
const kenNeedsFix = makeFile({
  id: "ken-unsorted",
  name: "ken_unsorted.bam",
  tag: "BAM",
  build: "hg38",
  status: "needs_fix",
  readiness: { coordinate_sorted: false },
  size_gb: 30,
});
const ladanOnlyFastq = makeFile({
  id: "ladan-fastq",
  name: "ladan_reads.fastq.gz",
  tag: "FASTQ",
  size_gb: 28,
});
const orphanDfasta = makeFile({
  id: "orphan-dfasta",
  name: "mystery.dfna.gz",
  tag: "dFASTA",
  build: "t2t",
  size_gb: 0.9,
});

const people: Person[] = [
  { id: "byron", name: "Byron", files: [byronCram, byronFastq] },
  { id: "ken", name: "Ken McDonald", files: [kenVcf, kenNeedsFix] },
  { id: "ladan", name: "Ladan", files: [ladanOnlyFastq] },
];

const acceptsMicroarray = (file: GenomeFile) => Boolean(file.path && acceptsDna(file.path));

test("filters compatible files per person and includes compatible unassigned files", () => {
  const view = buildLibrarySourceGroups({
    people,
    unassigned: [orphanDfasta],
    accepts: acceptsMicroarray,
  });

  assert.equal(view.selectableCount, 3);
  assert.equal(view.unavailableCount, 3);
  assert.equal(view.showingUnavailable, false);
  assert.deepEqual(
    view.groups.map((group) => [group.label, group.files.map((entry) => entry.file.id)]),
    [
      ["Byron", ["byron-cram"]],
      ["Ken McDonald", ["ken-vcf"]],
      ["Unassigned files", ["orphan-dfasta"]],
    ]
  );
});

test("floats selected person to the top and marks the selected file", () => {
  const view = buildLibrarySourceGroups({
    people,
    unassigned: [orphanDfasta],
    accepts: acceptsMicroarray,
    selectedPersonId: "ken",
    selectedPath: kenVcf.path,
  });

  assert.equal(view.groups[0]?.person?.id, "ken");
  assert.equal(view.groups[0]?.selected, true);
  assert.equal(view.groups[0]?.files[0]?.selected, true);
  assert.equal(view.groups[1]?.person?.id, "byron");
  assert.equal(view.groups[1]?.selected, false);
});

test("search matches person name, filename, file tag, reference build and multi-token queries", () => {
  const byName = buildLibrarySourceGroups({
    people,
    unassigned: [orphanDfasta],
    accepts: acceptsMicroarray,
    query: "mcdonald",
  });
  assert.deepEqual(
    byName.groups.map((group) => group.person?.id),
    ["ken"]
  );

  const byTag = buildLibrarySourceGroups({
    people,
    unassigned: [orphanDfasta],
    accepts: acceptsMicroarray,
    query: "dfasta",
  });
  assert.deepEqual(
    byTag.groups.map((group) => group.id),
    ["unassigned"]
  );

  const byBuildAlias = buildLibrarySourceGroups({
    people,
    unassigned: [orphanDfasta],
    accepts: acceptsMicroarray,
    query: "grch38",
  });
  assert.deepEqual(
    byBuildAlias.groups.flatMap((group) => group.files.map((entry) => entry.file.id)),
    ["byron-cram"]
  );

  const byMultiToken = buildLibrarySourceGroups({
    people,
    unassigned: [orphanDfasta],
    accepts: acceptsMicroarray,
    query: "byron cram hg38",
  });
  assert.deepEqual(
    byMultiToken.groups.flatMap((group) => group.files.map((entry) => entry.file.id)),
    ["byron-cram"]
  );
});

test("surfaces people with zero compatible files when searching their name or toggling showUnavailable", () => {
  const searched = buildLibrarySourceGroups({
    people,
    accepts: acceptsMicroarray,
    query: "ladan",
  });
  assert.equal(searched.groups.length, 1);
  assert.equal(searched.groups[0]?.person?.id, "ladan");
  assert.equal(searched.groups[0]?.selectableCount, 0);
  assert.equal(searched.groups[0]?.files[0]?.selectable, false);
  assert.equal(searched.groups[0]?.files[0]?.reason, "Not compatible with this task");

  const revealed = buildLibrarySourceGroups({
    people,
    accepts: acceptsMicroarray,
    showUnavailable: true,
  });
  assert.equal(revealed.groups.length, 3);
  const kenGroup = revealed.groups.find((group) => group.person?.id === "ken");
  assert.deepEqual(
    kenGroup?.files.map((entry) => [entry.file.id, entry.selectable, entry.reason]),
    [
      ["ken-vcf", true, undefined],
      ["ken-unsorted", false, "Needs coordinate sorting"],
    ]
  );
});

test("automatically shows unavailable files with reasons when the entire Library has zero compatible files", () => {
  const view = buildLibrarySourceGroups({
    people: [{ id: "ladan", name: "Ladan", files: [ladanOnlyFastq] }],
    accepts: acceptsMicroarray,
  });
  assert.equal(view.selectableCount, 0);
  assert.equal(view.unavailableCount, 1);
  assert.equal(view.showingUnavailable, true);
  assert.equal(view.groups.length, 1);
  assert.equal(view.groups[0]?.files[0]?.selectable, false);
});

test("allowNeedsFix enables repair tool forms to select needs_fix files while still rejecting being_made and online_only", () => {
  const acceptsConvert = (file: GenomeFile) => Boolean(file.path && acceptsConversionSource(file.path));
  const needsFixResult = evaluateLibraryFile(kenNeedsFix, {
    accepts: acceptsConvert,
    allowNeedsFix: true,
  });
  assert.equal(needsFixResult.selectable, true);

  const beingMade = evaluateLibraryFile(
    makeFile({ id: "making", name: "making.bam", tag: "BAM", status: "being_made" }),
    { accepts: acceptsConvert, allowNeedsFix: true }
  );
  assert.equal(beingMade.selectable, false);

  const onlineOnly = evaluateLibraryFile(
    makeFile({ id: "cloud", name: "cloud.cram", tag: "CRAM", status: "online_only" }),
    { accepts: acceptsConvert, allowNeedsFix: true }
  );
  assert.equal(onlineOnly.selectable, false);
});

test("fileDisplayFacts formats build, depth and size without empty placeholders", () => {
  const facts = fileDisplayFacts(byronCram);
  assert.equal(facts[0], "GRCh38 (hs38DH)");
  assert.match(facts[1] ?? "", /31\.2/);
  assert.ok(facts[2]);

  const minimal = fileDisplayFacts(makeFile({ id: "min", name: "min.vcf", tag: "VCF", size_gb: 0 }));
  assert.deepEqual(minimal, []);
});

test("findLibrarySourceByPath resolves both assigned and unassigned files via path or location", () => {
  const located: Person = {
    id: "remote-person",
    name: "Remote",
    files: [{ id: "f1", name: "r.cram", location: "/srv/r.cram", tag: "CRAM", size_gb: 1, status: "ready" }],
  };
  const foundPerson = findLibrarySourceByPath([...people, located], [orphanDfasta], "/srv/r.cram");
  assert.equal(foundPerson?.person?.id, "remote-person");
  assert.equal(foundPerson?.file.id, "f1");

  const foundUnassigned = findLibrarySourceByPath(people, [orphanDfasta], "/data/mystery.dfna.gz");
  assert.equal(foundUnassigned?.person, undefined);
  assert.equal(foundUnassigned?.file.id, "orphan-dfasta");

  assert.equal(findLibrarySourceByPath(people, [orphanDfasta], "/data/other.vcf"), undefined);
});
