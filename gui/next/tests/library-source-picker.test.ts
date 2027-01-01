import assert from "node:assert/strict";
import test from "node:test";
import { acceptsDna } from "../src/guided/dna-test.ts";
import { acceptsConversionSource } from "../src/guided/convert.ts";
import * as picker from "../src/components/library-source-picker.ts";
import type { GenomeFile, Person } from "../src/library.ts";

const {
  buildLibrarySourceGroups,
  evaluateLibraryFile,
  fileDisplayFacts,
  findLibrarySourceByPath,
  pickerCaseRequest,
  resolvePickerCaseMatch,
} = picker;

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
const orphanCfasta = makeFile({
  id: "orphan-cfasta",
  name: "mystery.cfa.gz",
  tag: "cFASTA",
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
    unassigned: [orphanCfasta],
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
      ["Unassigned files", ["orphan-cfasta"]],
    ]
  );
});

test("floats selected person to the top and marks the selected file", () => {
  const view = buildLibrarySourceGroups({
    people,
    unassigned: [orphanCfasta],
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
    unassigned: [orphanCfasta],
    accepts: acceptsMicroarray,
    query: "mcdonald",
  });
  assert.deepEqual(
    byName.groups.map((group) => group.person?.id),
    ["ken"]
  );

  const byTag = buildLibrarySourceGroups({
    people,
    unassigned: [orphanCfasta],
    accepts: acceptsMicroarray,
    query: "cfasta",
  });
  assert.deepEqual(
    byTag.groups.map((group) => group.id),
    ["unassigned"]
  );

  const byBuildAlias = buildLibrarySourceGroups({
    people,
    unassigned: [orphanCfasta],
    accepts: acceptsMicroarray,
    query: "grch38",
  });
  assert.deepEqual(
    byBuildAlias.groups.flatMap((group) => group.files.map((entry) => entry.file.id)),
    ["byron-cram"]
  );

  const byMultiToken = buildLibrarySourceGroups({
    people,
    unassigned: [orphanCfasta],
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
  const foundPerson = findLibrarySourceByPath([...people, located], [orphanCfasta], "/srv/r.cram");
  assert.equal(foundPerson?.person?.id, "remote-person");
  assert.equal(foundPerson?.file.id, "f1");

  const foundUnassigned = findLibrarySourceByPath(people, [orphanCfasta], "/data/mystery.cfa.gz");
  assert.equal(foundUnassigned?.person, undefined);
  assert.equal(foundUnassigned?.file.id, "orphan-cfasta");

  assert.equal(findLibrarySourceByPath(people, [orphanCfasta], "/data/other.vcf"), undefined);
});

const windowsFile = makeFile({
  id: "windows-cram",
  name: "Genome One.CRAM",
  tag: "CRAM",
  path: "D:\\Run A\\Genome One.CRAM",
});
const windowsPerson: Person = { id: "windows-person", name: "Synthetic person", files: [windowsFile] };

function selectedFileIds(input: Parameters<typeof buildLibrarySourceGroups>[0]): string[] {
  return buildLibrarySourceGroups(input).groups.flatMap((group) =>
    group.files.filter((entry) => entry.selected).map((entry) => entry.file.id)
  );
}

test("#3277: picker marks a unique Windows slash alias without rewriting paths", () => {
  for (const selectedPath of ["D:/Run A/Genome One.CRAM", "D:/Run A\\Genome One.CRAM"]) {
    for (const assigned of [true, false]) {
      const input = {
        people: assigned ? [windowsPerson] : [],
        unassigned: assigned ? [] : [windowsFile],
        accepts: acceptsMicroarray,
        selectedPath,
      };
      assert.deepEqual(selectedFileIds(input), [windowsFile.id]);
      assert.equal(input.selectedPath, selectedPath);
      assert.equal(buildLibrarySourceGroups(input).groups[0]?.files[0]?.path, windowsFile.path);
    }
  }
});

test("#3277: picker uses exact matches before aliases and requires a unique alias", () => {
  const exact = { ...windowsFile, id: "exact", path: "D:/Run A/Genome One.CRAM" };
  const input = { people: [windowsPerson], unassigned: [exact], accepts: acceptsMicroarray };
  assert.deepEqual(selectedFileIds({ ...input, selectedPath: exact.path }), [exact.id]);
  assert.deepEqual(selectedFileIds({ ...input, selectedPath: "D:/Run A\\Genome One.CRAM" }), []);
  assert.deepEqual(selectedFileIds({ ...input, selectedPath: exact.path, selectedPersonId: windowsPerson.id }), [
    windowsFile.id,
  ]);
  assert.deepEqual(selectedFileIds({ ...input, selectedPath: exact.path, selectedPersonId: "missing" }), []);
  assert.deepEqual(selectedFileIds({ ...input, selectedPath: "D:/Run A\\Genome One.CRAM", query: "synthetic" }), []);
});

test("#3277: duplicate exact paths keep all ticks and the first summary match", () => {
  for (const path of ["/data/Genome One.CRAM", windowsFile.path ?? ""]) {
    const first = { ...windowsFile, id: "first", path };
    const second = { ...windowsFile, id: "second", path };
    const orphan = { ...windowsFile, id: "orphan", path };
    const person = { ...windowsPerson, files: [first, second] };
    const input = { people: [person], unassigned: [orphan], accepts: acceptsMicroarray, selectedPath: `  ${path}  ` };
    assert.deepEqual(selectedFileIds(input), [first.id, second.id, orphan.id]);
    assert.deepEqual(selectedFileIds({ ...input, selectedPersonId: person.id }), [first.id, second.id]);
    assert.equal(findLibrarySourceByPath(input.people, input.unassigned, input.selectedPath)?.file, first);
    assert.equal(findLibrarySourceByPath([], [first, second], path)?.file, first);
  }
});

test("#3277: slash-only picker ticks leave summary lookup exact for path and location", () => {
  for (const inputPath of ["D:/Run A/Genome One.CRAM", "D:/Run A\\Genome One.CRAM"]) {
    for (const assigned of [true, false]) {
      const file = { ...windowsFile, path: undefined, location: windowsFile.path };
      const person = { ...windowsPerson, files: [file] };
      const people = assigned ? [person] : [];
      const unassigned = assigned ? [] : [file];
      const selectedPath = `  ${inputPath}  `;
      assert.deepEqual(selectedFileIds({ people, unassigned, accepts: () => true, selectedPath }), [file.id]);
      assert.equal(findLibrarySourceByPath(people, unassigned, selectedPath), undefined);
      assert.equal(findLibrarySourceByPath(people, unassigned, file.location ?? "")?.file, file);
      assert.equal(file.location, windowsFile.path);
    }
  }
});

test("#3277: picker display matching never folds case or normalizes path components", () => {
  for (const selectedPath of [
    "d:/Run A/Genome One.CRAM",
    "D:/run a/Genome One.CRAM",
    "D:/Run A/./Genome One.CRAM",
    "D:/Run A/child/../Genome One.CRAM",
    "D:/Run A//Genome One.CRAM",
    "//?/D:/Run A/Genome One.CRAM",
  ]) {
    assert.deepEqual(selectedFileIds({ people: [windowsPerson], accepts: acceptsMicroarray, selectedPath }), []);
  }
  for (const [path, selectedPath] of [
    ["/data/Run A\\file.cram", "/data/Run A/file.cram"],
    ["\\\\host\\share\\file.cram", "//host/share/file.cram"],
    ["D:Run A\\file.cram", "D:Run A/file.cram"],
  ]) {
    assert.deepEqual(
      selectedFileIds({ people: [], unassigned: [{ ...windowsFile, path }], accepts: acceptsMicroarray, selectedPath }),
      []
    );
  }
});

test("#3277: a live case match ticks only its picker row without changing eligibility or inference", () => {
  const selectedPath = "D:\\Run A\\genome one.cram";
  const input = {
    people: [windowsPerson],
    accepts: () => false,
    selectedPath,
    caseMatch: { file: windowsFile, person: windowsPerson },
  };
  assert.deepEqual(selectedFileIds(input), [windowsFile.id]);
  const row = buildLibrarySourceGroups(input).groups[0]?.files[0];
  assert.equal(row?.selectable, false);
  assert.equal(row?.path, windowsFile.path);
  assert.equal(findLibrarySourceByPath(input.people, [], selectedPath), undefined);
  assert.deepEqual(selectedFileIds({ ...input, selectedPersonId: "other" }), []);
  const exact = { ...windowsFile, id: "exact", path: selectedPath };
  assert.deepEqual(selectedFileIds({ ...input, unassigned: [exact] }), [exact.id]);
});

test("#3277: case lookup needs a fresh desktop scope and skips exact and slash matches", () => {
  const request = (path: string, scope?: string) =>
    pickerCaseRequest([windowsPerson], [], path, windowsPerson.id, scope, "revision");
  assert.equal(request("D:/Run A/genome one.cram"), undefined);
  for (const path of [windowsFile.path ?? "", "D:/Run A/Genome One.CRAM", "/data/x.cram", "//host/x.cram"]) {
    assert.equal(request(path, "scope"), undefined);
  }
  assert.deepEqual(request("D:/Run A/genome one.cram", "scope")?.body, {
    path: "D:/Run A/genome one.cram",
    person_id: windowsPerson.id,
    scope: "scope",
  });
});

test("#3277: canceled, ambiguous and wrong-person replies cannot mark a picker row", async (t) => {
  const saved = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = saved;
  });
  const path = "D:/Run A/genome one.cram";
  const request = pickerCaseRequest([windowsPerson], [], path, undefined, "scope", "revision");
  assert.ok(request);
  const response = { file_id: windowsFile.id, person_id: windowsPerson.id };
  const controller = new AbortController();
  globalThis.fetch = () => Promise.resolve(Response.json(response));
  const delayed = resolvePickerCaseMatch(request, controller.signal);
  controller.abort();
  assert.equal(await delayed, undefined);
  const current = new AbortController().signal;
  assert.equal((await resolvePickerCaseMatch(request, current))?.file, windowsFile);
  const duplicate = { ...request, rows: [...request.rows, ...request.rows] };
  assert.equal(await resolvePickerCaseMatch(duplicate, current), undefined);
  const orphan = pickerCaseRequest([], [windowsFile], path, undefined, "scope", undefined);
  assert.ok(orphan);
  assert.equal(await resolvePickerCaseMatch(orphan, current), undefined);
  globalThis.fetch = () => Promise.resolve(Response.json({ ...response, person_id: "" }));
  assert.equal((await resolvePickerCaseMatch(orphan, current))?.file, windowsFile);
  globalThis.fetch = () => Promise.resolve(Response.json({}, { status: 404 }));
  assert.equal(await resolvePickerCaseMatch(request, current), undefined);
});
