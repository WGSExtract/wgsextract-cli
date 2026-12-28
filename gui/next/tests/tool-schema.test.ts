import assert from "node:assert/strict";
import test from "node:test";
import {
  collectParams,
  effectiveToolSchema,
  groupedFields,
  pathField,
  pathPicker,
  type InputSchema,
} from "../src/tools/schema.ts";
import { jobTitle, savedRecipeSelector, savedRecipeSlug, toolHref } from "../src/jobs/details.ts";
import {
  compatibleFile,
  fileInferenceKey,
  opForFiles,
  primaryInputs,
  repairDraft,
  repairTarget,
  sourceFormats,
} from "../src/tools/context.ts";
import { taskById } from "../src/tasks/registry.ts";
import { inferenceFilesForTask, partForFiles, taskParts } from "../src/tasks/task-tools.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { catalog, recipeReceiptHref } from "../src/tools/catalog.ts";
import { toolTaskHref } from "../src/tasks/routes.ts";
import {
  initialRecipeDrafts,
  normalizeRecipeParams,
  recipeErrors,
  recipeFor,
  regionErrors,
  resolveRows,
  scoresOp,
} from "../src/tools/recipes.ts";
import { acceptsPath, addSources, linkedSources, peopleFor, sourceRule } from "../src/tools/multi-sources.ts";
import { libraryPedigree } from "../src/tools/pedigree.ts";
import { chromosomeRows, ystrRows } from "../src/tools/compact-results.ts";
import { applyToolDraftUpdate, prepareToolCheck, savedToolProblems } from "../src/tools/form-validation.ts";

const paths = { type: "array", items: { type: "string", format: "path" } };
const relate = sourceRule("ancestry/relate", { properties: { inputs: paths } });
const exampleFile = (name: string, tag: string, readiness?: GenomeFile["readiness"]): GenomeFile => ({
  id: name,
  name,
  location: `/example/${name}`,
  tag,
  size_gb: 1,
  status: "ready",
  readiness,
});

test("#2009: switching from a Y chromosome set cannot submit stale Y-only options", () => {
  assert.deepEqual(inactiveFields("reads/region", { target: "mt", y_scope: "associated", formats: "bam,vcf" }), [
    "y_scope",
    "poz",
    "ybrowse",
  ]);
  assert.deepEqual(inactiveFields("reads/region", { target: "y", formats: "bam" }), ["ybrowse"]);
});

test("#1993: relatedness prefers an indexed alignment, skips unindexed reads and explains DNA-test-only people", () => {
  assert.ok(relate);
  const trio = {
    people: [
      {
        id: "p1",
        name: "First",
        files: [exampleFile("calls.vcf.gz", "VCF"), exampleFile("reads.cram", "CRAM", { index: "present" })],
      },
      {
        id: "p2",
        name: "Second",
        files: [
          exampleFile("bad.bam", "BAM", { index: "missing" }),
          exampleFile("calls2.vcf.gz", "VCF"),
          exampleFile("blocks.g.vcf.gz", "VCF"),
          exampleFile("other.vcf.gz", "gVCF"),
        ],
      },
      {
        id: "p3",
        name: "Third",
        files: [exampleFile("kit.txt", "KIT")],
      },
    ],
    unassigned: [],
    unlisted: [],
  };
  const [first, second, third] = peopleFor(relate, trio);
  assert.ok(first && second && third);
  assert.deepEqual(
    first.files.map(({ name }) => name),
    ["reads.cram", "calls.vcf.gz"]
  );
  assert.deepEqual(
    second.files.map(({ name }) => name),
    ["calls2.vcf.gz"]
  );
  assert.match(third.reason, /Only microarray files/);
  assert.equal(acceptsPath(relate, "/outside/example.somalier"), true);
  assert.equal(acceptsPath(relate, "/outside/example.cfa.gz"), true);
  assert.equal(acceptsPath(relate, "/outside/example.zip"), false);
  assert.equal(acceptsPath(relate, "/outside/blocks.g.vcf.gz"), false);
  assert.equal(acceptsPath(relate, "https://example.test/reads.bam"), false);
  assert.deepEqual(
    linkedSources(relate, trio, ["calls2.vcf.gz", "calls.vcf.gz"], "p1", "reads.cram").map(({ name }) => name),
    ["calls2.vcf.gz", "calls.vcf.gz"]
  );
  assert.deepEqual(linkedSources(relate, trio, [], "p1", "reads.cram"), []);
  assert.deepEqual(linkedSources(relate, trio, undefined, "p1", "calls2.vcf.gz"), []);
});

for (const [operation, extension, tag, properties] of [
  ["vcf/merge", "vcf.gz", "VCF", { extra_vcf: paths, vcf_input: { type: "string", format: "path" } }],
  ["reads/merge", "bam", "BAM", { inputs: paths }],
  ["microarray/merge", "txt.gz", "RAW", { inputs: paths }],
] as const) {
  test(`#1993: ${operation} accepts multiple files from the same person but not another person's files`, () => {
    const rule = sourceRule(operation, { properties });
    assert.ok(rule);
    const first = {
      id: "first",
      name: "First",
      files: [exampleFile(`first.${extension}`, tag), exampleFile(`second.${extension}`, tag)],
    };
    const second = { id: "second", name: "Second", files: [exampleFile(`other.${extension}`, tag)] };
    const people = peopleFor(rule, { people: [first, second], unassigned: [], unlisted: [] });
    assert.deepEqual(
      addSources(
        rule,
        [],
        people.flatMap(({ files }) => files)
      ).map(({ name }) => name),
      [`first.${extension}`, `second.${extension}`]
    );
  });
}

test("#2009: FASTQ recipes need a chosen operation and liftover needs a target", () => {
  const schema = { properties: {} };
  assert.match(recipeErrors("reads/merge", "merge-fastq", schema, {}).merge_lanes ?? "", /choose at least one/i);
  assert.deepEqual(recipeErrors("reads/merge", "merge-fastq", schema, { interleave: true }), {});
  assert.deepEqual(recipeErrors("reads/merge", "merge-reads", schema, {}), {});
  assert.match(recipeErrors("reads/split", "split-fastq", schema, {}).split_pairs ?? "", /choose at least one/i);
  assert.deepEqual(recipeErrors("reads/split", "split-fastq", schema, { split_runs: true }), {});
  const input = "/allowed/kit.txt";
  assert.match(recipeErrors("microarray/liftover", "liftover-raw", schema, { input }).target ?? "", /target build/i);
  assert.deepEqual(recipeErrors("microarray/liftover", "liftover-raw", schema, { input, target: "38" }), {});
});

test("#2181: reads/merge and reads/align recipes hide fields belonging to the other mode", () => {
  assert.deepEqual(inactiveFields("reads/merge", {}, "merge-reads"), [
    "input",
    "merge_lanes",
    "merge_runs",
    "interleave",
  ]);
  assert.deepEqual(inactiveFields("reads/merge", {}, "merge-fastq"), [
    "inputs",
    "output",
    "cram",
    "attach_rg",
    "sample",
    "ref",
  ]);
  assert.deepEqual(inactiveFields("reads/align", {}, "align"), ["species"]);
  assert.ok(inactiveFields("reads/align", { species: "dog" }, "pet-align").includes("aligner"));
  assert.ok(!inactiveFields("reads/align", { species: "dog" }, "pet-align").includes("species"));
  assert.deepEqual(initialRecipeDrafts("reads/align", "pet-align"), { species: "dog" });
  assert.deepEqual(initialRecipeDrafts("reads/align", "pet-align", "cat"), { species: "cat" });
});

test("#1993: expected family uses only selected, unambiguous parents and actual sex facts", () => {
  const child: Person = { id: "child", name: "Child", relationship: "daughter", files: [] };
  const father: Person = { id: "father", name: "Father", relationship: "father", files: [] };
  const mother: Person = { id: "mother", name: "Mother", relationship: "mother of Child", files: [] };
  const pick = (person: Person, sex?: string) => {
    const file = { ...exampleFile(`${person.id}.cram`, "CRAM"), sex };
    return { person, file, name: file.name, path: file.location ?? "" };
  };
  const sketch = { name: "other.somalier", path: "/example/other.somalier" };
  const selected = [pick(child), sketch, pick(father), pick(mother, "Female")];
  assert.deepEqual(
    libraryPedigree([child, father, mother], selected).map(({ record }) => record),
    ["1,0,4,0", "3,0,0,0", "4,0,0,2"]
  );
  const otherDad = { ...father, id: "other", name: "Other" };
  assert.deepEqual(
    libraryPedigree([child, father, otherDad, mother], selected.slice(0, 3)).map(({ record }) => record),
    ["1,0,0,0", "3,0,0,0"]
  );
  const bareMother = { ...mother, relationship: "mother" };
  assert.equal(
    libraryPedigree([child, father, bareMother], [pick(child), pick(father), pick(bareMother)])[0]?.record,
    "1,0,0,0"
  );
  const self = { ...child, relationship: "self" };
  assert.equal(libraryPedigree([self, father, mother], [pick(self), ...selected.slice(1)])[0]?.record, "1,3,4,0");
  assert.equal(
    libraryPedigree([self, father, otherDad, mother], [pick(self), ...selected.slice(1)])[0]?.record,
    "1,0,4,0"
  );
});

const schema: InputSchema = {
  required: ["input"],
  "x-ui-groups": [
    { id: "aligner", label: "Aligner" },
    { id: "resources", label: "Resources" },
  ],
  properties: {
    input: { type: "string", format: "path", "x-ui-group": "future" },
    aligner: { type: "string", enum: ["auto", "example"], default: "auto", "x-ui-group": "aligner" },
    gpu: { type: ["boolean", "null"], "x-ui-group": "aligner", "x-ui-advanced": true },
    threads: { type: "integer", minimum: 1, "x-ui-group": "resources", "x-ui-order": 2 },
    lanes: { type: "array", items: { type: "string", format: "path" }, minItems: 2 },
  },
};

test("#2006: unknown groups keep required fields reachable and advanced is optional", () => {
  const sections = groupedFields(schema);
  assert.deepEqual(
    sections.map((section) => [section.label, section.fields.map((field) => field.name)]),
    [
      ["Essentials", ["input"]],
      ["Aligner", ["aligner", "gpu"]],
      ["Resources", ["threads"]],
      ["Options", ["lanes"]],
    ]
  );
  assert.equal(sections[1]?.fields[1]?.advanced, true);
});

test("#2006: defaults stay omitted while explicit false and arrays retain their types", () => {
  const result = collectParams(schema, {
    input: "/example/read.bam",
    gpu: false,
    threads: "4",
    lanes: "/r 1\n/r 2",
    unexpected: "ignored",
  });
  assert.deepEqual(
    { ...result.params },
    { input: "/example/read.bam", gpu: false, threads: 4, lanes: ["/r 1", "/r 2"] }
  );
  assert.deepEqual(Object.keys(result.errors), []);
  const invalid = collectParams(schema, { threads: "0", lanes: "/r1" });
  assert.deepEqual(Object.keys(invalid.errors).sort(), ["input", "lanes", "threads"]);
  assert.ok(collectParams(schema, { input: " " }).errors.input);
});

test("#1992: a variant table uses the compatible VCF field, not the inherited alignment field", () => {
  const params: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      vcf_input: { type: "string", format: "path" },
    },
  };
  const file: GenomeFile = {
    id: "sample",
    name: "fixture.g.vcf.gz",
    location: "/fixture/fixture.g.vcf.gz",
    tag: "gVCF",
    size_gb: 1,
    status: "ready",
  };
  const [field] = primaryInputs("vcf/export", params);
  assert.equal(field?.name, "vcf_input");
  assert.ok(compatibleFile(file, "vcf/export", "vcf_input"));
  assert.equal(compatibleFile(file, "inspect", "input"), true);
  assert.equal(compatibleFile(file, "inspect/build", "input"), false);
  assert.equal(compatibleFile({ ...file, status: "being_made" }, "vcf/export", "vcf_input"), false);
});

test("fileInferenceKey ignores display changes and tracks source compatibility", () => {
  const file: GenomeFile = {
    id: "sample",
    name: "sample.bam",
    path: "/fixture/sample.bam",
    tag: "BAM",
    build: "GRCh38",
    size_gb: 1,
    status: "ready",
    readiness: { coordinate_sorted: true, index: "present" },
  };
  const key = fileInferenceKey(file);
  assert.equal(fileInferenceKey({ ...file, name: "Renamed", readiness: { ...file.readiness } }), key);
  const changes: Partial<GenomeFile>[] = [
    { id: "other" },
    { location: "/other/sample.bam" },
    { tag: "CRAM" },
    { build: "GRCh37" },
    { readiness: { coordinate_sorted: false, index: "present" } },
    { readiness: { coordinate_sorted: true, index: "stale" } },
    { status: "being_made" },
  ];
  for (const change of changes) assert.notEqual(fileInferenceKey({ ...file, ...change }), key, JSON.stringify(change));
});

test("#2062: prefill distinguishes source alignments, calls and optional FASTQ overrides", () => {
  const path = { type: "string", format: "path" };
  const file = (tag: string): GenomeFile => ({
    id: tag,
    name: "fixture",
    location: "/fixture/source",
    tag,
    size_gb: 1,
    status: "ready",
  });
  const field = (op: string, tag: string, names = ["input"]) =>
    primaryInputs(op, {
      properties: Object.fromEntries(names.map((name) => [name, path])),
    }).find(({ name }) => compatibleFile(file(tag), op, name))?.name;
  const alignment = ["input", "r1", "r2"];
  const imputation = ["input", "vcf_input"];
  assert.equal(field("reads/align", "FASTQ", alignment), "r1");
  assert.equal(field("reads/align", "BAM", alignment), "r1");
  assert.equal(field("reads/align", "CRAM", alignment), "r1");
  assert.equal(compatibleFile(file("CRAM"), "reads/align", "r2"), false);
  assert.equal(field("reads/realign", "BAM", alignment), "input");
  assert.equal(field("reads/realign", "FASTQ", alignment), undefined);
  assert.equal(field("call/small", "CRAM"), "input");
  assert.equal(field("call/phase", "VCF", imputation), undefined);
  assert.equal(field("call/mt", "BAM"), "input");
  assert.equal(field("call/y", "VCF"), undefined);
  assert.equal(field("call/impute", "BAM", imputation), "input");
  assert.equal(field("call/impute", "VCF", imputation), "vcf_input");
});

test("#1992: an index repair fills the typed field without putting the affected path in the link", () => {
  const path = "/fixture/private-reads.bam";
  const target = repairTarget({ repair_op: "reads/index", path }, "call/all");
  assert.ok(target);
  assert.ok(!target.href.includes(path));
  assert.match(target.href, /^\/next\/task\/check\?tool=sort-index&/);
  const query = new URLSearchParams(target.href.split("?")[1]);
  target.remember?.();
  assert.deepEqual(repairDraft("reads/index", query.get("repair"), schema), { input: path });
  assert.equal(repairDraft("reads/sort", query.get("repair"), schema), undefined);
  const second = repairTarget({ repair_op: "reads/index", path: "/fixture/other.bam" }, "call/all");
  second?.remember?.();
  assert.equal(repairDraft("reads/index", query.get("repair"), schema), undefined);
});

test("#1992: catalog operations keep required inputs accessible even when a server adds fields", () => {
  for (const { slug, ops } of catalog) for (const op of ops) assert.ok(recipeFor(op, slug), `${slug}: ${op}`);
  const description: InputSchema = {
    required: ["future_input"],
    properties: {
      future_input: { type: "string", format: "path", "x-ui-advanced": true },
      network: { type: "string" },
      allow_large_download: { type: "boolean" },
    },
  };
  const [future] = resolveRows(description, recipeFor("call/small", "deepvariant"));
  assert.equal(future?.name, "future_input");
  assert.equal(future?.advanced, false);
  assert.ok(!resolveRows(description).some(({ name }) => name === "network" || name === "allow_large_download"));
});

test("#1992: an empty score checklist cannot silently start the server’s default annotation chain", () => {
  const chain: InputSchema = {
    properties: {
      annotations: { type: "string", default: "clinvar,revel,phylop,gnomad,vep" },
    },
  };
  assert.ok(recipeErrors(scoresOp, "scores", chain, {}).annotations);
  assert.ok(recipeErrors(scoresOp, "scores", chain, { annotations: "" }).annotations);
  assert.deepEqual(recipeErrors(scoresOp, "scores", chain, { annotations: "gnomad,revel" }), {});
  assert.deepEqual(recipeErrors(scoresOp, "annotation-chain", chain, {}), {});
});

test("#2201: microarray tool recipe defaults to Classic recommended formats and exposes the full matrix", () => {
  assert.deepEqual(initialRecipeDrafts("microarray/make", "microarray"), { formats: "all,23andme_v5,23andme_v35" });
  assert.deepEqual(initialRecipeDrafts("lineage/y", "y-haplogroup"), { tree: "yfull,theytree,ftdna,isogg" });
  assert.deepEqual(initialRecipeDrafts("lineage/mt", "mt-haplogroup"), {
    tree: "yfull-mtree-rcrs,phylotree-fu-rcrs,phylotree-rcrs,mitotree-rcrs",
  });
  assert.deepEqual(initialRecipeDrafts(scoresOp, "scores"), { annotations: "" });
  assert.deepEqual(initialRecipeDrafts("call/all", "call-variants"), {});
  const formats = recipeFor("microarray/make", "microarray")?.rows.find(
    (row) => typeof row !== "string" && row.name === "formats"
  );
  assert.ok(formats && typeof formats !== "string");
  assert.equal(formats.matrix, "microarray");
  assert.equal(formats.choices?.length, 34);

  const schema: InputSchema = { properties: { formats: { type: "string" } } };
  assert.match(
    recipeErrors("microarray/make", "microarray", schema, { formats: "aadr_2m" }).formats ?? "",
    /AADR SNP panels/
  );
  assert.match(
    recipeErrors(
      "microarray/make",
      "microarray",
      schema,
      { formats: "23andme_v5, AADR-2M" },
      { aadr2mInstalled: false }
    ).formats ?? "",
    /AADR SNP panels/
  );
  assert.deepEqual(
    recipeErrors("microarray/make", "microarray", schema, { formats: "23andme_v5,aadr_2m" }, { aadr2mInstalled: true }),
    {}
  );

  const aadrSchema: InputSchema = {
    properties: { formats: { type: "string" }, aadr_sample_id: { type: "string" } },
  };
  assert.match(
    recipeErrors("microarray/make", "microarray", aadrSchema, { formats: "aadr_1240k", aadr_sample_id: "research 01" })
      .aadr_sample_id ?? "",
    /1–39 ASCII letters/
  );
  assert.deepEqual(
    recipeErrors(
      "microarray/make",
      "microarray",
      aadrSchema,
      { formats: "aadr_1240k", aadr_sample_id: " research_01 " },
      { aadr2mInstalled: true }
    ),
    {}
  );
  assert.deepEqual(
    recipeErrors("microarray/make", "microarray", aadrSchema, { formats: "23andme_v5", aadr_sample_id: "research 01" }),
    {}
  );

  const trimmedParams: Record<string, string> = { aadr_sample_id: " research_01 " };
  normalizeRecipeParams("microarray/make", trimmedParams);
  assert.deepEqual(trimmedParams, { aadr_sample_id: "research_01" });

  const blankParams: Record<string, string> = { aadr_sample_id: "   " };
  normalizeRecipeParams("microarray/make", blankParams);
  assert.deepEqual(blankParams, {});

  assert.match(
    savedToolProblems("microarray/make", undefined, { formats: "23andme_v5,aadr_2m" }, false).formats ?? "",
    /AADR SNP panels/
  );
  assert.match(
    savedToolProblems("microarray/make", undefined, { formats: "23andme_v5,aadr_2m" }, true, true).formats ?? "",
    /Couldn’t check installed data/
  );
  assert.deepEqual(savedToolProblems("microarray/make", undefined, { formats: "23andme_v5" }, true, true), {});
  assert.deepEqual(savedToolProblems("microarray/make", undefined, { formats: "23andme_v5,aadr_2m" }, true), {});
  assert.deepEqual(savedToolProblems("microarray/make", undefined, { formats: "23andme_v5" }, false), {});
  assert.deepEqual(savedToolProblems("call/all", undefined, { formats: "aadr_2m" }, false), {});
});

test("#2009: compatibility only lists capabilities the connected operation describes", () => {
  const local = { type: "string", format: "path" };
  const input = { properties: { input: local, vep_assembly: { type: ["string", "null"], enum: ["GRCh38", null] } } };
  assert.ok(recipeCompatibility("annotate/vep", input)?.formats.includes("VCF"));
  assert.deepEqual(recipeCompatibility("annotate/vep", input)?.builds, ["GRCh38"]);
  assert.deepEqual(recipeCompatibility("annotate/vep", { properties: {} })?.formats, []);
  const trio = { properties: { proband: local, mother: local, father: local } };
  assert.ok(recipeCompatibility("vcf/trio", trio, ["proband", "mother", "father"])?.formats.includes("CRAM"));
});

test("#2009: score source modes follow live fields and order can change without duplicating IDs", () => {
  const properties = {
    trait: { type: "string" },
    pgs_id: { type: "string" },
    pgs_ids: { type: "array", items: { type: "string" } },
  };
  assert.equal(recipeMode("health/pgs", { properties: { trait: properties.trait } }), undefined);
  const mode = recipeMode("health/pgs", { properties });
  assert.ok(mode);
  assert.equal(activeMode(mode.options, { pgs_id: "PGS000018" }), "pgs_id");
  const ordered = moveValue(["PGS000018", "PGS000002"], 1, -1);
  assert.deepEqual(ordered, ["PGS000002", "PGS000018"]);
  assert.deepEqual(moveValue(ordered, 0, -1), ordered);
  assert.ok(validPgsIds(ordered));
  assert.ok(!validPgsIds(["PGS000018", "PGS000018"]));
});

test("#2009: the saved reader keeps real zero counts and does not coerce unverified outcome fields", () => {
  assert.ok(!verifiedReceipt({ id: "other", op: "annotate/vep" }, "expected", "annotate/vep"));
  assert.ok(!verifiedReceipt({ id: "expected", op: "call/all" }, "expected", "annotate/vep"));
  const metrics = { variants: 0, assumed_variants: 5, types: "snp,indel" };
  assert.deepEqual(
    resultFacts("call/all", metrics).map(({ value }) => value),
    ["snp,indel", 0]
  );
  assert.deepEqual(resultFacts("call/all", { variants: "0" }), []);
  const scores = scoreRows({
    scores: [
      { pgs_id: "PGS000018", score_sum: -0.5, match_rate: 0.75, percentile: null },
      { pgs_id: "PGS000002", match_rate: 2, percentile: 105, variants_matched: 0 },
    ],
  });

  test("#2009: the chromosome reader distinguishes recorded zero breadth from missing coverage", () => {
    const chromosomes = [
      { "Seq Name": "chr1", "Map ARD": "0.0", "# Segs Map": "3", "Breadth Coverage": "0%" },
      { "Seq Name": "chr2", "Map ARD": "", "# Segs Map": "-1", "Breadth Coverage": "101%" },
      { "Map ARD": "1337" },
    ];
    assert.deepEqual(chromosomeRows({ chromosomes }), [
      { name: "chr1", depth: 0, mapped: 3, breadth: 0 },
      { name: "chr2", depth: undefined, mapped: undefined, breadth: undefined },
    ]);
    const [call] = ystrRows({ calls: [{ marker: "DYS393", value: "12.2", status: "called", value_verified: "yes" }] });
    assert.equal(call?.value, "12.2");
    assert.equal(call?.verified, false);
  });
  assert.deepEqual(
    scores.map((row) => row.map(({ value }) => value)),
    [
      ["PGS000018", -0.5, 0.75],
      ["PGS000002", 0],
    ]
  );
});
import { recipeCompatibility } from "../src/tools/compatibility.ts";
import { diagnosticAdvice } from "../src/jobs/failure-advice.ts";
import { moveValue, validPgsIds } from "../src/tools/ordered-values.ts";
import { activeMode, inactiveFields, recipeMode } from "../src/tools/recipe-modes.ts";
import { resultFacts, scoreRows, verifiedReceipt } from "../src/tools/result-readers.ts";
import { indexRepair, repairPlan } from "../src/routes/library/repair-plan.ts";

test("#2176: unsorted VCF repair plans queue vcf/sort with new_copy and route preflight diagnostics to Sort VCF", () => {
  const plain = exampleFile("unsorted.vcf", "VCF", {
    coordinate_sorted: false,
    quick_sort: true,
    repairs: [
      { op: "vcf/sort", path: "/example/unsorted.vcf", params: { input: "/example/unsorted.vcf", new_copy: true } },
    ],
  });
  const gvcf = exampleFile("unsorted.g.vcf.gz", "gVCF", {
    coordinate_sorted: false,
    quick_sort: true,
    repairs: [
      {
        op: "vcf/sort",
        path: "/example/unsorted.g.vcf.gz",
        params: { input: "/example/unsorted.g.vcf.gz", new_copy: true },
      },
    ],
  });
  const plan = repairPlan([{ id: "ada", name: "Ada", files: [plain, gvcf] }], [], () => undefined);
  assert.equal(plan.title, "Fix Library files");
  assert.deepEqual(indexRepair(plain), {
    kind: "eligible",
    op: "vcf/sort",
    params: { input: "/example/unsorted.vcf", new_copy: true },
    creates: "unsorted_sorted.vcf.gz and its index (.tbi or .csi) beside the original",
  });
  assert.deepEqual(indexRepair(gvcf), {
    kind: "eligible",
    op: "vcf/sort",
    params: { input: "/example/unsorted.g.vcf.gz", new_copy: true },
    creates: "unsorted_sorted.g.vcf.gz and its index (.tbi or .csi) beside the original",
  });
  const target = repairTarget(
    {
      repair: {
        op: "vcf/sort",
        path: "/example/unsorted.vcf",
        params: { input: "/example/unsorted.vcf", new_copy: false },
      },
    },
    ""
  );
  assert.equal(target?.label, "Review VCF sort");
  assert.match(target?.href ?? "", /^\/next\/task\/check\?tool=sort-index&op=vcf%2Fsort/);
  assert.equal(
    diagnosticAdvice({
      code: "variant_not_indexable",
      repair: {
        op: "vcf/sort",
        path: "/example/unsorted.vcf",
        params: { input: "/example/unsorted.vcf", new_copy: true },
      },
    })?.title,
    "This VCF needs to be sorted before it can be indexed"
  );
});

test("VCF quality forms omit options that belong to a different engine", () => {
  assert.ok(inactiveFields("qc/vcf", {}).includes("pedigree"));
  assert.deepEqual(inactiveFields("qc/vcf", { engine: "variantqc" }), ["samples", "trio_errors"]);
  assert.deepEqual(inactiveFields("qc/vcf", { engine: "granite" }), ["extra_vcf", "ref", "memory"]);
});

test("small-caller forms leave out options for the other callers", () => {
  const deepvariant = inactiveFields("call/small", { caller: "deepvariant" });
  assert.ok(deepvariant.includes("scatter") && deepvariant.includes("variants"));
  assert.ok(!deepvariant.includes("checkpoint") && !deepvariant.includes("gpu"));
  const freebayes = inactiveFields("call/small", { caller: "freebayes" });
  assert.ok(freebayes.includes("gpu") && freebayes.includes("reference_evidence"));
});

test("live receipt links honor supported tool slugs", () => {
  assert.equal(
    recipeReceiptHref("reads/extract", "job", "yfull"),
    toolTaskHref("yfull", { op: "reads/extract", receipt: "job" })
  );
  assert.equal(
    recipeReceiptHref("call/small", "job", "deepvariant"),
    toolTaskHref("deepvariant", { op: "call/small", receipt: "job" })
  );
  assert.equal(
    recipeReceiptHref("call/small", "job", "yfull"),
    toolTaskHref("call-variants", { op: "call/small", receipt: "job" })
  );
});

test("saved selectors seed modes without their own tool slug", () => {
  assert.deepEqual(initialRecipeDrafts("call/small", "call-variants", "indel"), { variants: "indel" });
  assert.deepEqual(initialRecipeDrafts("qc/vcf", "vcf-quality", "granite"), { engine: "granite" });
  assert.deepEqual(initialRecipeDrafts("qc/vcf", "vcf-quality", "variantqc"), { engine: "variantqc" });
  assert.deepEqual(initialRecipeDrafts("qc/vcf", "vcf-quality", "indel"), {});
  assert.deepEqual(initialRecipeDrafts("qc/multiqc", "multiqc", "metrics"), { metrics_only: true });
  assert.deepEqual(initialRecipeDrafts("qc/multiqc", "multiqc", "other"), {});
  assert.deepEqual(inactiveFields("qc/multiqc", { metrics_only: true }), ["force"]);
  assert.deepEqual(inactiveFields("qc/multiqc", { metrics_only: false }), []);
  assert.equal(recipeFor("qc/multiqc", "multiqc")?.action, "Build quality report");
  assert.equal(recipeFor("qc/multiqc", "multiqc")?.output, "MultiQC HTML report");
  assert.equal(recipeFor("qc/multiqc", "multiqc", { metrics_only: true })?.action, "Summarize quality metrics");
  assert.equal(recipeFor("qc/multiqc", "multiqc", { metrics_only: true })?.output, "Combined metrics");
  const multiqcSchema: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      metrics_only: { type: "boolean", default: false },
      force: { type: "boolean", default: false },
    },
    required: ["input"],
  };
  const reportInput = resolveRows(multiqcSchema, recipeFor("qc/multiqc", "multiqc"), "qc/multiqc").find(
    ({ name }) => name === "input"
  );
  const metricsInput = resolveRows(
    multiqcSchema,
    recipeFor("qc/multiqc", "multiqc", { metrics_only: true }),
    "qc/multiqc"
  ).find(({ name }) => name === "input");
  assert.equal(reportInput?.label, "Report or folder");
  assert.equal(reportInput?.presentation?.help, "Choose a saved report or a folder containing reports.");
  assert.equal(metricsInput?.label, "Saved result or folder");
  assert.equal(metricsInput?.presentation?.help, "Choose a saved result or a folder containing saved results.");
  assert.equal(jobTitle({ op: "qc/multiqc" }), "Combined quality report");
  assert.equal(jobTitle({ op: "qc/multiqc", recipe_selector: "metrics" }), "MultiQC metrics");
  assert.equal(jobTitle({ op: "qc/multiqc", recipe_selector: "metrics" }, "Alice"), "MultiQC metrics for Alice");
});

test("#2181: saved cat alignment preserves selector=cat for New run, and pet-align stays FASTQ-only", () => {
  const catJob = {
    id: "job-cat",
    op: "reads/align",
    kind: "job" as const,
    status: "succeeded" as const,
    created: "2026-12-15T00:00:00Z",
    recipe_selector: "cat",
  };
  const slug = savedRecipeSlug(catJob);
  const selector = savedRecipeSelector(catJob);
  assert.equal(slug, "pet-align");
  assert.equal(selector, "cat");
  assert.equal(toolHref(catJob.op, slug, selector), toolTaskHref("pet-align", { op: "reads/align", selector: "cat" }));
  assert.deepEqual(initialRecipeDrafts("reads/align", slug, selector), { species: "cat" });

  // Pet alignment accepts FASTQ only (not BAM/CRAM) and hides human platforms.
  assert.deepEqual(sourceFormats("reads/align", "r1", "pet-align"), ["FASTQ"]);
  assert.deepEqual(sourceFormats("reads/align", "r1", "align"), ["FASTQ", "BAM", "CRAM"]);
  assert.equal(compatibleFile(exampleFile("cat_R1.fastq.gz", "FASTQ"), "reads/align", "r1", "pet-align"), true);
  assert.equal(compatibleFile(exampleFile("human.bam", "BAM"), "reads/align", "r1", "pet-align"), false);
  const alignSchema: InputSchema = {
    properties: {
      r1: { type: "string", format: "path" },
      platform: { type: "string", enum: ["illumina", "ont"] },
    },
  };
  assert.deepEqual(recipeCompatibility("reads/align", alignSchema, [], "pet-align"), {
    formats: ["FASTQ"],
    builds: [],
    platforms: [],
  });
});

test("#2181: opForFiles and partForFiles route FASTQ to Merge FASTQ and BAM to Merge reads", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalLocation = globalThis.location;
  const originalWindow = globalThis.window;
  const originalDocument = globalThis.document;
  t.after(() => {
    globalThis.fetch = originalFetch;
    Object.defineProperty(globalThis, "location", { value: originalLocation, configurable: true, writable: true });
    Object.defineProperty(globalThis, "window", { value: originalWindow, configurable: true, writable: true });
    Object.defineProperty(globalThis, "document", { value: originalDocument, configurable: true, writable: true });
  });
  Object.defineProperty(globalThis, "location", {
    value: { origin: "http://127.0.0.1:8080" },
    configurable: true,
    writable: true,
  });
  Object.defineProperty(globalThis, "window", { value: {}, configurable: true, writable: true });
  Object.defineProperty(globalThis, "document", {
    value: { querySelector: () => null },
    configurable: true,
    writable: true,
  });
  const mergeSchema = {
    op: "reads/merge",
    kind: "job",
    params: {
      properties: {
        inputs: paths,
        input: { type: "string", format: "path" },
      },
    },
  };
  const splitSchema = {
    op: "reads/split",
    kind: "job",
    params: { properties: { input: { type: "string", format: "path" } } },
  };
  globalThis.fetch = (input: URL | RequestInfo) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const body = url.endsWith("/v1/ops/reads/split") ? splitSchema : mergeSchema;
    return Promise.resolve(
      new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } })
    );
  };

  const fastq = exampleFile("sample_L001_R1_001.fastq.gz", "FASTQ");
  const bam = exampleFile("sample.bam", "BAM");
  const signal = new AbortController().signal;
  assert.equal(await opForFiles(["reads/merge"], [fastq], signal, "merge-fastq"), "reads/merge");
  assert.equal(await opForFiles(["reads/merge"], [fastq], signal, "merge-reads"), undefined);
  const task = taskById("combine-split");
  assert.ok(task);
  const parts = taskParts(task);
  assert.equal((await partForFiles(parts, [fastq], signal))?.tool.slug, "merge-fastq");
  assert.equal((await partForFiles(parts, [bam], signal))?.tool.slug, "merge-reads");

  // /next/task/combine-split/unassigned/<file>: unassigned FASTQ resolves via catalog.unassigned() -> Merge FASTQ.
  const unassignedFastqFiles = inferenceFilesForTask({
    fileSlug: fastq.id,
    fileId: fastq.id,
    person: undefined,
    personSlug: "unassigned",
    unassigned: [bam, fastq],
  });
  assert.deepEqual(unassignedFastqFiles, [fastq]);
  assert.equal((await partForFiles(parts, unassignedFastqFiles, signal))?.tool.slug, "merge-fastq");
  const unassignedBamFiles = inferenceFilesForTask({
    fileSlug: bam.id,
    fileId: bam.id,
    person: undefined,
    personSlug: "unassigned",
    unassigned: [bam, fastq],
  });
  assert.equal((await partForFiles(parts, unassignedBamFiles ?? [], signal))?.tool.slug, "merge-reads");
});

test("#2181: literal_region satisfies custom extraction without sending both region fields", () => {
  const details = {
    op: "reads/extract",
    kind: "job" as const,
    summary: "Extract reads",
    params: {
      properties: {
        input: { type: "string", format: "path" },
        region: { type: "string" },
        literal_region: { type: "string" },
        gene: { type: "string" },
      },
      required: ["input"],
    },
  };
  const base = {
    op: "reads/extract",
    slug: "region",
    details,
    inactive: [],
    hasMate: false,
    paired: false,
    multiSelected: [],
    familyOption: false,
    useLibraryPed: false,
    familyRecords: [],
    regionChooser: true,
    regionGene: true,
    hasPanelScope: false,
    regionMode: "coordinates" as const,
    requirePair: false,
    aadr2mInstalled: true,
    trioCount: 0,
    repair: null,
  };

  const literalOnly = prepareToolCheck({
    ...base,
    drafts: { input: "/allowed/sample.bam", region: "", literal_region: "unmapped" },
    regionValue: "",
  });
  assert.deepEqual(literalOnly.problems, {});
  assert.equal(literalOnly.params.literal_region, "unmapped");
  assert.equal(literalOnly.params.region, undefined);

  const bothFilled = prepareToolCheck({
    ...base,
    drafts: { input: "/allowed/sample.bam", region: "chr1:1-100", literal_region: "unmapped" },
    regionValue: "chr1:1-100",
  });
  assert.ok(bothFilled.problems.literal_region);

  assert.ok(regionErrors("coordinates", { region: "", literal_region: "" }).region);
  assert.deepEqual(regionErrors("coordinates", { region: "", literal_region: "unmapped" }), {});
  assert.ok(regionErrors("coordinates", { region: "chr1:1-100", literal_region: "unmapped" }).literal_region);
});

test("#2301: newly curated task recipes validate inputs, hide inactive mode fields, and keep Library sources", () => {
  // vcf/compare keeps reference_evidence active in concordance mode and validates labels/modes
  assert.deepEqual(inactiveFields("vcf/compare", {}).sort(), ["exclude", "include"]);
  assert.deepEqual(inactiveFields("vcf/compare", { mode: "shared" }).sort(), ["emit_partition_vcfs", "emit_variants"]);
  assert.ok(recipeErrors("vcf/compare", "vcf-compare", { properties: {} }, { callset: "/a.vcf.gz" }).callset);
  assert.ok(
    recipeErrors("vcf/compare", "vcf-compare", { properties: {} }, { callset: "1bad=/a.vcf.gz\nb=/b.vcf.gz" }).callset
  );
  assert.ok(
    recipeErrors("vcf/compare", "vcf-compare", { properties: {} }, { callset: "a=/a.vcf.gz\nb=/b.vcf.gz\na=/c.vcf.gz" })
      .callset
  );
  assert.deepEqual(
    recipeErrors("vcf/compare", "vcf-compare", { properties: {} }, { callset: "a=/a.vcf.gz\nb=/b.vcf.gz" }),
    {}
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", sample: "c=NA" }
    ).sample
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", gvcf: "b=/b.g.vcf.gz" }
    ).gvcf
  );
  assert.deepEqual(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", gvcf: "b=/b.g.vcf.gz", reference_evidence: "gvcf" }
    ),
    {}
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", mode: "shared", include: "a" }
    ).include
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", mode: "shared", include: "a\nc" }
    ).include
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", mode: "unique", include: "a" }
    ).exclude
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", mode: "unique", include: "a", exclude: "a" }
    ).exclude
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz", atomize: true }
    ).ref
  );
  assert.ok(
    recipeErrors(
      "vcf/compare",
      "vcf-compare",
      { properties: {} },
      { callset: "a=/a.vcf.gz\nb=/b.vcf.gz\nc=/c.vcf.gz", emit_partition_vcfs: true }
    ).emit_partition_vcfs
  );

  // vcf/compare concordance payload retains reference_evidence and gvcf
  const compareCheck = prepareToolCheck({
    op: "vcf/compare",
    slug: "vcf-compare",
    details: {
      op: "vcf/compare",
      kind: "job",
      summary: "Compare VCFs",
      params: {
        required: ["callset"],
        properties: {
          callset: { type: "array", items: { type: "string" } },
          mode: { type: "string", enum: ["concordance", "shared", "unique"], default: "concordance" },
          reference_evidence: { type: "string", enum: ["none", "gvcf"], default: "none" },
          gvcf: { type: "array", items: { type: "string" } },
        },
      },
    },
    drafts: {
      callset: "a=/a.vcf.gz\nb=/b.vcf.gz",
      mode: "concordance",
      reference_evidence: "gvcf",
      gvcf: "b=/b.g.vcf.gz",
    },
    inactive: inactiveFields("vcf/compare", { mode: "concordance" }),
    hasMate: false,
    paired: false,
    multiSelected: [],
    familyOption: false,
    useLibraryPed: false,
    familyRecords: [],
    regionChooser: false,
    regionGene: false,
    hasPanelScope: false,
    regionMode: "whole",
    requirePair: false,
    aadr2mInstalled: true,
    trioCount: 0,
    repair: null,
  });
  assert.deepEqual(compareCheck.problems, {});
  assert.equal(compareCheck.params.reference_evidence, "gvcf");
  assert.deepEqual(compareCheck.params.gvcf, ["b=/b.g.vcf.gz"]);

  // vcf/compare validates the exact untrimmed nonblank lines that schema.ts submits (e.g. " b" is rejected)
  const paddedIncludeCheck = prepareToolCheck({
    op: "vcf/compare",
    slug: "vcf-compare",
    details: {
      op: "vcf/compare",
      kind: "job",
      summary: "Compare VCFs",
      params: {
        required: ["callset"],
        properties: {
          callset: { type: "array", items: { type: "string" } },
          mode: { type: "string", enum: ["concordance", "shared", "unique"], default: "concordance" },
          include: { type: "array", items: { type: "string" } },
          exclude: { type: "array", items: { type: "string" } },
        },
      },
    },
    drafts: {
      callset: "a=/a.vcf.gz\nb=/b.vcf.gz",
      mode: "shared",
      include: "a\n b",
    },
    inactive: inactiveFields("vcf/compare", { mode: "shared" }),
    hasMate: false,
    paired: false,
    multiSelected: [],
    familyOption: false,
    useLibraryPed: false,
    familyRecords: [],
    regionChooser: false,
    regionGene: false,
    hasPanelScope: false,
    regionMode: "whole",
    requirePair: false,
    aadr2mInstalled: true,
    trioCount: 0,
    repair: null,
  });
  assert.deepEqual(paddedIncludeCheck.params.include, ["a", " b"]);
  assert.ok(paddedIncludeCheck.problems.include);
  assert.ok(
    recipeErrors("vcf/compare", "vcf-compare", { properties: {} }, { callset: " a=/a.vcf.gz\nb=/b.vcf.gz" }).callset
  );

  // lookup/variant requires one of rsid/gene/locus and rejects rsid + gene together
  assert.ok(recipeErrors("lookup/variant", "lookup", { properties: {} }, { input: "/a.vcf.gz" }).rsid);
  assert.ok(recipeErrors("lookup/variant", "lookup", { properties: {} }, { rsid: "rs429358", gene: "APOE" }).gene);
  assert.deepEqual(recipeErrors("lookup/variant", "lookup", { properties: {} }, { rsid: "rs429358" }), {});
  assert.deepEqual(
    recipeErrors(
      "lookup/variant",
      "lookup",
      { properties: {} },
      { rsid: "rs429358", locus: "GRCh38:chr19:44908684:T>C" }
    ),
    {}
  );
  assert.deepEqual(
    recipeErrors("lookup/variant", "lookup", { properties: {} }, { locus: "GRCh38:chr19:44908684:T>C" }),
    {}
  );

  // methylation/regions mode-dependent fields, validation, and bedMethyl + alignment browsing formats
  assert.deepEqual(sourceFormats("methylation/regions", "input"), ["BAM", "CRAM", "BEDMETHYL"]);
  assert.equal(compatibleFile(exampleFile("sample.bam", "BAM"), "methylation/regions", "input"), true);
  assert.deepEqual(inactiveFields("methylation/regions", { preset: "cpg-islands" }).sort(), [
    "downstream",
    "phase_blocks",
    "upstream",
  ]);
  assert.deepEqual(inactiveFields("methylation/regions", { preset: "promoters", partition_hp: true }), []);
  assert.ok(
    recipeErrors(
      "methylation/regions",
      "methylation-regions",
      { properties: {} },
      { preset: "imprinted-dmrs", build: "t2t" }
    ).preset
  );
  assert.ok(
    recipeErrors("methylation/regions", "methylation-regions", { properties: {} }, { input: "/sample.bam" })
      .partition_hp
  );
  assert.ok(
    recipeErrors(
      "methylation/regions",
      "methylation-regions",
      { properties: {} },
      { input: "/sample.bedmethyl", partition_hp: true }
    ).partition_hp
  );
  assert.deepEqual(
    recipeErrors(
      "methylation/regions",
      "methylation-regions",
      { properties: {} },
      { input: "/sample.bam", partition_hp: true, preset: "imprinted-dmrs", build: "hg38" }
    ),
    {}
  );

  // annotate/gtex and annotate/regulatory accept Library VCF inputs on both vcf_input and input
  const vcfParams: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      vcf_input: { type: "string", format: "path" },
    },
  };
  const vcfFile = exampleFile("sample.vcf.gz", "VCF");
  for (const op of ["annotate/gtex", "annotate/regulatory"]) {
    assert.deepEqual(
      primaryInputs(op, vcfParams).map(({ name }) => name),
      ["vcf_input", "input"]
    );
    assert.equal(compatibleFile(vcfFile, op, "vcf_input"), true);
    assert.equal(compatibleFile(vcfFile, op, "input"), true);
  }

  // reads/restore output_r2 opens an output path picker
  assert.equal(
    pathPicker("reads/restore", {
      name: "output_r2",
      label: "Read 2 output FASTQ",
      required: false,
      advanced: false,
      schema: { type: "string", format: "path" },
    }).mode,
    "output"
  );

  // qc/coverage validates conditional input requirement when status is not set (including --quick)
  const coverageSchema: InputSchema = {
    required: [],
    properties: {
      input: { type: ["string", "null"], format: "path" },
      quick: { type: "boolean", default: false },
      status: { type: "boolean", default: false },
    },
  };
  const coverageDetails = {
    op: "qc/coverage",
    kind: "job" as const,
    summary: "Coverage",
    certification: "tested",
    command: "qc coverage",
    params: coverageSchema,
  };
  const coverageCheckBase = {
    op: "qc/coverage",
    details: coverageDetails,
    inactive: [],
    hasMate: false,
    paired: false,
    multiSelected: [],
    familyOption: false,
    useLibraryPed: false,
    familyRecords: [],
    regionChooser: false,
    regionGene: false,
    hasPanelScope: false,
    regionMode: "whole" as const,
    regionValue: "",
    requirePair: false,
    aadr2mInstalled: true,
    trioCount: 0,
    repair: null,
  };
  const emptyQuick = prepareToolCheck({
    ...coverageCheckBase,
    slug: "coverage-sample",
    drafts: { quick: true },
  });
  assert.ok(emptyQuick.problems.input);
  assert.equal(emptyQuick.params.quick, true);
  const emptyExact = prepareToolCheck({
    ...coverageCheckBase,
    slug: "coverage",
    drafts: {},
  });
  assert.ok(emptyExact.problems.input);
  const statusOnly = prepareToolCheck({
    ...coverageCheckBase,
    slug: "coverage",
    drafts: { status: true },
  });
  assert.deepEqual(statusOnly.problems, {});
  const readyQuick = prepareToolCheck({
    ...coverageCheckBase,
    slug: "coverage-sample",
    drafts: { quick: true, input: "/data/a.cram" },
  });
  assert.deepEqual(readyQuick.problems, {});
  assert.equal(readyQuick.params.quick, true);
});

test("#2181: reads/convert clears r1/r2 when switching between uBAM input and FASTQ output modes", () => {
  const drafts: Record<string, string | boolean> = {
    to: "ubam",
    r1: "/data/original_R1.fastq.gz",
    r2: "/data/original_R2.fastq.gz",
    ref: "/refs/hs38.fa",
  };
  const errors: Record<string, string> = { r1: "stale", r2: "stale" };

  // In uBAM mode with r1, ref is hidden as inactive.
  assert.ok(inactiveFields("reads/convert", drafts).includes("ref"));
  assert.ok(!inactiveFields("reads/convert", { to: "ubam", input: "/data/sample.bam" }).includes("ref"));

  // Switching to FASTQ clears input FASTQ drafts so they never overwrite original reads as outputs.
  applyToolDraftUpdate({
    op: "reads/convert",
    name: "to",
    value: "fastq",
    drafts,
    errors,
    rows: [],
  });
  assert.equal(drafts.to, "fastq");
  assert.equal(drafts.r1, "");
  assert.equal(drafts.r2, "");
  assert.equal(errors.r1, undefined);
  assert.equal(errors.r2, undefined);

  // Switching back from FASTQ output filenames to uBAM also clears r1/r2.
  drafts.r1 = "custom_R1.fastq.gz";
  drafts.r2 = "custom_R2.fastq.gz";
  applyToolDraftUpdate({
    op: "reads/convert",
    name: "to",
    value: "ubam",
    drafts,
    errors,
    rows: [],
  });
  assert.equal(drafts.r1, "");
  assert.equal(drafts.r2, "");

  // Target-aware recipes give per-format action/output/lesson and role-accurate r1/r2 labels.
  const schema: InputSchema = {
    properties: {
      to: { type: "string", enum: ["cram", "bam", "fastq", "ubam"] },
      input: { type: "string", format: "path" },
      r1: { type: "string" },
      r2: { type: "string" },
    },
    required: ["to"],
  };
  assert.equal(recipeFor("reads/convert", "convert-format", "cram")?.action, "Make CRAM");
  assert.equal(recipeFor("reads/convert", "convert-format", "bam")?.action, "Make BAM");
  assert.equal(recipeFor("reads/convert", "convert-format", "fastq")?.action, "Extract FASTQ");
  assert.equal(recipeFor("reads/convert", "convert-format", "ubam")?.action, "Make unaligned BAM");

  const fastqRows = resolveRows(schema, recipeFor("reads/convert", "convert-format", "fastq"), "reads/convert");
  assert.equal(fastqRows.find(({ name }) => name === "r1")?.label, "Read 1 FASTQ filename");
  assert.equal(fastqRows.find(({ name }) => name === "r2")?.label, "Read 2 FASTQ filename");

  const ubamRows = resolveRows(schema, recipeFor("reads/convert", "convert-format", "ubam"), "reads/convert");
  assert.equal(ubamRows.find(({ name }) => name === "r1")?.label, "Read 1");
  assert.equal(ubamRows.find(({ name }) => name === "r2")?.label, "Read 2");

  // Live schema shape: r1/r2 lack static format:"path", so effectiveToolSchema promotes them
  // to input file pickers & Library FASTQ choices ONLY when to === "ubam", keeping FASTQ mode plain text.
  const ubamSchema = effectiveToolSchema("reads/convert", schema, { to: "ubam" });
  const ubamEffectiveRows = resolveRows(
    ubamSchema,
    recipeFor("reads/convert", "convert-format", "ubam"),
    "reads/convert"
  );
  const ubamR1 = ubamEffectiveRows.find(({ name }) => name === "r1");
  const ubamR2 = ubamEffectiveRows.find(({ name }) => name === "r2");
  assert.ok(ubamR1 && ubamR2);
  assert.equal(pathField(ubamR1), true);
  assert.equal(pathField(ubamR2), true);
  assert.equal(pathPicker("reads/convert", ubamR1).mode, "file");
  assert.equal(pathPicker("reads/convert", ubamR2).mode, "file");
  assert.deepEqual(
    primaryInputs("reads/convert", ubamSchema).map(({ name }) => name),
    ["input", "r1"]
  );
  assert.deepEqual(sourceFormats("reads/convert", "r1"), ["FASTQ"]);

  const fastqSchema = effectiveToolSchema("reads/convert", schema, { to: "fastq" });
  const fastqEffectiveRows = resolveRows(
    fastqSchema,
    recipeFor("reads/convert", "convert-format", "fastq"),
    "reads/convert"
  );
  const fastqR1 = fastqEffectiveRows.find(({ name }) => name === "r1");
  const fastqR2 = fastqEffectiveRows.find(({ name }) => name === "r2");
  assert.ok(fastqR1 && fastqR2);
  assert.equal(pathField(fastqR1), false);
  assert.equal(pathField(fastqR2), false);
  assert.deepEqual(
    primaryInputs("reads/convert", fastqSchema).map(({ name }) => name),
    ["input"]
  );
});

test("#2165: Y haplogroup accepts microarray files, other Y tools don't", () => {
  assert.deepEqual(
    ["RAW", "KIT", "VCF", "BAM"].map((tag) => sourceFormats("lineage/y", "input").includes(tag)),
    [true, true, true, true]
  );
  assert.ok(!sourceFormats("lineage/y-private", "input").includes("RAW"));
  assert.ok(!sourceFormats("lineage/y-str", "input").includes("RAW"));
});

test("#2161: both segment comparison samples select VCF or microarray sources", () => {
  assert.deepEqual(sourceFormats("qc/segments", "input"), ["VCF", "RAW", "KIT"]);
  assert.deepEqual(sourceFormats("qc/segments", "input2"), ["VCF", "RAW", "KIT"]);
});

test("#3074: listing and removing dense suffix-array files never offers a whole genome", () => {
  for (const op of ["ref/list", "ref/remove"]) {
    const drafts = initialRecipeDrafts(op, "sort-index");
    assert.deepEqual(drafts, { dense_sa: true });
    const hidden = inactiveFields(op, drafts);
    assert.ok(hidden.includes("genome") && hidden.includes("expected"), op);
    assert.ok(!hidden.includes("ref") && !hidden.includes("dense_sa"), op);
  }
});
