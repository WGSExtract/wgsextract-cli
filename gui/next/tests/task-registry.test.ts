import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import { defaultPolicy, isHealthGatedTask, isUngatedAdvancedTask } from "../../app/shared/policy.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { activeLocale, setLocale, type Locale } from "../src/locale.ts";
import { setUseNamesInLinks, syncRouteEntities } from "../src/router.ts";
import { maternalTool } from "../src/sample-sex.ts";
import { searchEntries } from "../src/search.ts";
import { personTaskHref, topTasks } from "../src/tasks/person.ts";
import { taskById, taskForTool, taskGroups, taskOnlyTools, tasks } from "../src/tasks/registry.ts";
import { geneHref, taskHref, tasksHref, toolTaskHref } from "../src/tasks/routes.ts";
import { partOps, taskSearchText, wrappedTool } from "../src/tasks/task-tools.ts";
import { entrySlugs } from "../src/caller-batch/matrix.ts";
import { catalog, toolForOperation } from "../src/tools/catalog.ts";
import { compactRecipes } from "../src/tools/compatibility.ts";
import { fileRecipeHidden } from "../src/tools/file-recipes.ts";
import { recipeFor, resolveRows, scoresOp } from "../src/tools/recipes.ts";
import type { FieldSchema } from "../src/tools/schema.ts";
import { conversionJobParams } from "../src/guided/convert-jobs.ts";
import { conversions, convertRequest } from "../src/guided/convert.ts";
import { dnaRequest } from "../src/guided/dna-test.ts";
import {
  ancestryControls,
  collectGuidedOptions,
  conversionControls,
  microarrayControls,
  remainingOptionFields,
  genomeExportControls,
} from "../src/guided/guided-options.ts";

const LOCALES: readonly Locale[] = ["en", "de", "fr", "pt-BR"];

function apiSchema() {
  const context: {
    WGSMSchema?: { ops: Record<string, { fields: Record<string, FieldSchema>; required: string[] }> };
  } = {};
  vm.runInNewContext(readFileSync(new URL("../dev-mock/shared/data/api-schema.js", import.meta.url), "utf8"), context);
  assert.ok(context.WGSMSchema?.ops, "api-schema.js must define WGSMSchema.ops");
  return context.WGSMSchema.ops;
}

function file(overrides: Partial<GenomeFile> & Pick<GenomeFile, "id" | "tag">): GenomeFile {
  const name = `${overrides.id}.${overrides.tag.toLowerCase()}`;
  return { name, path: `/fixture/${name}`, size_gb: 1, status: "ready", ...overrides };
}

test("#2301: every operation reachable from the old tool catalog maps to a task", () => {
  for (const tool of catalog) {
    const ops = tool.slug === "scores" ? [scoresOp, ...tool.ops] : tool.ops;
    for (const op of ops) {
      const match = taskForTool(tool.slug, op === scoresOp ? undefined : op);
      assert.ok(match, `${tool.slug} ${op} has no task`);
      assert.ok(partOps(match.part).includes(op) || op === scoresOp, `${match.task.id} doesn't offer ${op}`);
    }
  }
});

test("#2301: nothing is command-line only; every API operation has a task or its own page", () => {
  // Reference, program and example data stay on their own pages; the caller matrix runs the bcftools callers.
  const ownPage = /^(?:ref|data|tools)\/|^library\/(?:examples\/(?:get|list|remove)|list|show|scan|add|remove|set)$/;
  const callerMatrix = new Set(["call/small"]);
  // A generator of small fake genomes for tests, not a person's task.
  const developerOnly = new Set(["dev/fake-data"]);
  const reachable = new Set(tasks.flatMap((task) => task.parts.flatMap(partOps)));
  const missing = Object.keys(apiSchema()).filter(
    (op) => !reachable.has(op) && !ownPage.test(op) && !callerMatrix.has(op) && !developerOnly.has(op)
  );
  assert.deepEqual(missing, []);
  assert.ok(entrySlugs.has("call-variants"), "the bcftools callers run from Find variants");
});

test("#2301: the full forms for DNA tests, Convert, Ancestry and HIrisPlex-S keep every task field", () => {
  const api = apiSchema();
  const guidedTasks = tasks.filter(({ page }) => page !== "tools" && page !== "yfull" && page !== "cfasta");
  const forms = new Map(
    guidedTasks.flatMap(({ parts }) => parts.flatMap((part) => partOps(part).map((op) => [op, part.tool] as const)))
  );
  // Sort/index and read sampling also have full forms on their own tasks.
  for (const { op } of conversions) {
    const tool = toolForOperation(op);
    assert.ok(tool && taskForTool(tool.slug, op), `${op} needs a full form`);
    forms.set(op, tool.slug);
  }

  // Connectivity is app policy, not a task parameter. Public-data prompts handle downloads separately.
  const appManaged = new Set(["network", "allow_large_download", "download"]);
  for (const [op, slug] of forms) {
    const entry = api[op];
    assert.ok(entry, `missing mock schema for ${op}`);
    const fields = resolveRows({ properties: entry.fields, required: entry.required }, recipeFor(op, slug), op);
    assert.deepEqual(
      fields.map(({ name }) => name).sort(),
      Object.keys(entry.fields)
        .filter((name) => !appManaged.has(name))
        .sort(),
      `${op}: a task option was lost from the full form`
    );
  }
});

test("#2301: inline guided options cover the schema without duplicating a curated field", () => {
  const api = apiSchema();
  const ancestry = taskById("haplogroups");
  assert.ok(ancestry);
  const cases: readonly { op: string; slug?: string; curated: readonly string[] }[] = [
    { op: "microarray/make", curated: microarrayControls },
    { op: "reads/extract", slug: "yfull", curated: genomeExportControls("reads/extract") },
    { op: "consensus/cfasta", slug: "consensus-fasta", curated: genomeExportControls("consensus/cfasta") },
    ...conversions.map(({ op, to }) => ({ op, curated: conversionControls(op, to) })),
    ...ancestry.parts.flatMap((part) => partOps(part).map((op) => ({ op, curated: ancestryControls(op, false) }))),
    { op: "ancestry/admixture", curated: ancestryControls("ancestry/admixture", true) },
  ];
  const managed = new Set(["network", "allow_large_download", "download"]);
  for (const { op, slug, curated } of cases) {
    const entry = api[op];
    const tool = toolForOperation(op, slug);
    assert.ok(entry && tool, op);
    const options = remainingOptionFields(
      { properties: entry.fields, required: entry.required },
      op,
      tool.slug,
      curated
    );
    assert.deepEqual(
      [...curated, ...options.map(({ name }) => name)].sort(),
      Object.keys(entry.fields)
        .filter((name) => !managed.has(name))
        .sort(),
      op
    );
  }
});

test("guided Convert and Microarray payloads use only fields in the CLI catalog", () => {
  const api = apiSchema();
  for (const choice of conversions) {
    const { id, op, for: source } = choice;
    const inputs = [];
    if (source !== "CRAM") inputs.push("/fixture/source.bam");
    if (source !== "BAM") inputs.push("/fixture/source.cram");
    if (id === "ubam") inputs.push("/fixture/source.fq.gz");
    for (const input of inputs) {
      const request = convertRequest({
        input,
        choice,
        reference: "/fixture/ref.fa",
        outdir: "/fixture/results",
        version: "3.1",
        threads: 4,
        percent: 10,
      });
      assert.ok(request, `${op} (${id}): ${input}`);
      const params = conversionJobParams(op, request, "one");
      const opSpec = api[op];
      assert.ok(opSpec, op);
      assert.deepEqual(
        Object.keys(params).filter((key) => !Object.hasOwn(opSpec.fields, key)),
        [],
        op
      );
    }
  }

  const params = dnaRequest({
    input: "/fixture/source.vcf.gz",
    selected: ["all", "aadr_ho"],
    strand: "keep",
    quality: 20,
    depth: 10,
    reasons: true,
    sample: "sample",
    reference: "/fixture/ref.fa",
    aadrSampleId: "sample",
    aadrSex: "M",
  });
  assert.ok(params);
  const microarraySpec = api["microarray/make"];
  assert.ok(microarraySpec);
  assert.deepEqual(
    Object.keys(params).filter((key) => !Object.hasOwn(microarraySpec.fields, key)),
    []
  );
});

test("guided option drafts use schema types and do not accept a nonlocal path", () => {
  const schema = {
    properties: { threads: { type: "integer", minimum: 1 }, outdir: { type: "string", format: "path" } },
  };
  const valid = collectGuidedOptions(schema, "microarray/make", { threads: "4", outdir: "/fixture/results" });
  assert.equal(valid.params.threads, 4);
  assert.equal(valid.params.outdir, "/fixture/results");
  assert.deepEqual(valid.errors, {});
  const invalid = collectGuidedOptions(schema, "microarray/make", { threads: "0", outdir: "https://example.invalid/" });
  assert.deepEqual(Object.keys(invalid.errors).sort(), ["outdir", "threads"]);
});

test("#2301: expert actions and capabilities that were CLI-only have tasks", () => {
  const advanced = new Map([
    ["reads/unsort", "indexes"],
    ["reads/unindex", "indexes"],
    ["vcf/compress", "indexes"],
    ["annotate/custom", "copy-annotations"],
    ["annotate/chain", "annotation-chain"],
    ["health/panel/audit", "panel-audit"],
  ]);
  for (const [op, id] of advanced) {
    const tool = toolForOperation(op);
    assert.ok(tool, op);
    const match = taskForTool(tool.slug, op);
    assert.equal(match?.task.id, id, op);
    assert.equal(match?.task.group, "advanced", op);
  }
  const formerlyCliOnly = new Map([
    ["lookup/variant", "gene"],
    ["reads/archive", "save-space"],
    ["lineage/y-private", "private-y"],
    ["ancestry/roh", "roh"],
    ["qc/segments", "shared-dna"],
    ["report/diff", "report-changes"],
  ]);
  for (const [op, id] of formerlyCliOnly) {
    const tool = toolForOperation(op);
    assert.ok(tool, op);
    assert.equal(taskForTool(tool.slug, op)?.task.id, id, op);
  }
  assert.equal(taskById("yfull")?.parts[0]?.tool, "yfull");
  assert.equal(taskById("cfasta")?.parts[0]?.tool, "consensus-fasta");
});

test("#2301: the registry is consistent: unique ids, known groups, known tools and op subsets", () => {
  assert.equal(new Set(tasks.map(({ id }) => id)).size, tasks.length);
  assert.equal(new Set(taskOnlyTools.map(({ slug }) => slug)).size, taskOnlyTools.length);
  for (const { slug } of taskOnlyTools)
    assert.equal(
      catalog.find((tool) => tool.slug === slug),
      undefined,
      slug
    );
  for (const task of tasks) {
    assert.ok(taskGroups.includes(task.group), task.id);
    assert.equal(Boolean(task.health), task.group === "health", `${task.id}: health tasks are the health group`);
    assert.equal(
      Boolean(task.health),
      isHealthGatedTask(task.id),
      `${task.id}: health flag must come from policy clinical.health_gate.gated_tasks`
    );
    assert.ok(task.parts.length, task.id);
    for (const part of task.parts) {
      const tool = wrappedTool(part.tool);
      assert.ok(tool, `${task.id}: unknown tool ${part.tool}`);
      for (const op of part.ops ?? []) assert.ok(tool.ops.includes(op), `${task.id}: ${part.tool} has no ${op}`);
    }
  }
  const guided = new Map(tasks.filter(({ page }) => page !== "tools").map(({ id, page }) => [page, id]));
  assert.deepEqual(Object.fromEntries(guided), {
    "dna-test": "microarray",
    ancestry: "haplogroups",
    convert: "convert",
    cfasta: "cfasta",
    yfull: "yfull",
    "hirisplex-s": "hirisplex-s",
  });
  assert.deepEqual(
    tasks.filter(({ health }) => health).map(({ id }) => id),
    ["personal-report", "report-changes", "medicines", "pgs"]
  );
  for (const id of ["gene", "annotate", "gene-typing"]) {
    assert.equal(Boolean(taskById(id)?.health), false, `${id} should not be behind HealthGate`);
  }
  assert.deepEqual(
    tasks.filter(({ multiPerson }) => multiPerson).map(({ id }) => id),
    ["relatives", "shared-dna", "trio", "several-people"]
  );
  // Owner-approved #2: panel-audit & roh remain ungated in advanced group.
  const policyHealthGate = defaultPolicy().clinical.health_gate;
  assert.ok(policyHealthGate.consent_version >= 1);
  for (const ungatedId of ["panel-audit", "roh"]) {
    assert.equal(Boolean(taskById(ungatedId)?.health), false, `${ungatedId} must stay ungated`);
    assert.equal(isUngatedAdvancedTask(ungatedId), true);
  }
});

test("#2301: task names, descriptions and groups resolve in every locale, with Classic names in search", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  for (const locale of LOCALES) {
    setLocale(locale);
    for (const task of tasks) {
      for (const value of [task.name, task.about])
        assert.ok(value && !value.startsWith("next."), `${task.id} ${locale}`);
    }
  }
  setLocale("en");
  const find = (term: string) => tasks.filter((task) => taskSearchText(task).includes(term.toLowerCase()));
  for (const [term, id] of [
    ["Generate cFASTA", "cfasta"],
    ["yFull", "yfull"],
    ["Generate Microarray files", "microarray"],
    ["Ancestral Roots", "haplogroups"],
    ["Pet FastQ", "pet"],
    ["Workflows", "several-people"],
    ["Analyze & Report", "check"],
    ["Extract & Transform", "extract"],
  ] as const) {
    assert.ok(
      find(term).some((task) => task.id === id),
      `${term} should find ${id}`
    );
  }
});

test("#2301: task routes carry the person, file and wrapped tool", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  const person = { id: "gordon", name: "Gordon McDonald", files: [{ id: "bam1", name: "gordon.bam" }] };
  syncRouteEntities([person], []);
  setUseNamesInLinks(false);
  const p = "3zhcj5";
  assert.equal(tasksHref(), "/next/tasks");
  assert.equal(tasksHref(person), `/next/tasks/${p}`);
  assert.equal(taskHref("microarray", { person }), `/next/task/microarray/${p}`);
  assert.match(
    taskHref("convert", { person, file: person.files[0] }),
    new RegExp(`^/next/task/convert/${p}/[0-9a-z]{6}$`)
  );
  assert.equal(toolTaskHref("yfull"), "/next/task/yfull");
  assert.equal(toolTaskHref("y-haplogroup"), "/next/task/haplogroups?tool=y-haplogroup");
  assert.equal(toolTaskHref("mt-haplogroup"), "/next/task/haplogroups?tool=mt-haplogroup");
  assert.match(
    maternalTool(person, person.files[0]),
    new RegExp(`^/next/task/haplogroups/${p}/[0-9a-z]{6}\\?tool=mt-haplogroup$`)
  );
  assert.equal(toolTaskHref("sort-index", { op: "reads/index" }), "/next/task/check?tool=sort-index&op=reads%2Findex");
  assert.equal(toolTaskHref("sort-index", { op: "vcf/compress" }), "/next/task/indexes?op=vcf%2Fcompress");
  assert.equal(
    toolTaskHref("convert-format", { op: "reads/convert" }),
    "/next/task/convert?tool=convert-format&op=reads%2Fconvert"
  );
  assert.equal(toolTaskHref("gene", { person }), `/next/gene/${p}`);
  assert.equal(
    toolTaskHref("gene", { op: "lookup/gene", receipt: "job-1" }),
    "/next/task/gene?op=lookup%2Fgene&receipt=job-1"
  );
  assert.equal(geneHref(), "/next/gene");
  assert.equal(taskHref("check", { fileSegment: "reads-def456" }), "/next/task/check/unassigned/reads-def456");
});

test("#2301: the person page's short list is the top tasks that fit, with health tasks after acknowledgement", () => {
  const bam = file({ id: "bam", tag: "BAM" });
  const vcf = file({ id: "vcf", tag: "VCF" });
  const fastq = file({ id: "reads", tag: "FASTQ" });
  assert.deepEqual(
    topTasks([bam], { health: false }).map(({ id }) => id),
    ["microarray", "haplogroups", "yfull", "convert", "variants", "check"]
  );
  assert.deepEqual(
    topTasks([vcf], { health: false }).map(({ id }) => id),
    ["microarray", "haplogroups", "check", "cfasta", "annotate", "relatives"]
  );
  assert.deepEqual(
    topTasks([vcf], { health: true }).map(({ id }) => id),
    ["microarray", "haplogroups", "check", "cfasta", "annotate", "medicines"]
  );
  assert.deepEqual(
    topTasks([fastq], { health: true }).map(({ id }) => id),
    ["convert", "check", "align"]
  );
  const cram = file({ id: "cram", tag: "CRAM" });
  const person = { id: "p", name: "Pat", files: [bam, cram, vcf, fastq] } as Person;
  const [microarray, align, annotate] = ["microarray", "align", "annotate"].map(taskById);
  assert.ok(microarray && align && annotate);
  const fileOf = (href: string) => href.split("/")[5];
  // Guided pages prefer alignments; the other tasks need a single fitting file.
  assert.equal(fileOf(personTaskHref(microarray, person, [bam, vcf])), fileOf(personTaskHref(align, person, [bam])));
  assert.equal(fileOf(personTaskHref(microarray, person, [bam, cram, vcf])), undefined);
  assert.equal(
    fileOf(personTaskHref(microarray, person, [bam, cram, vcf], { ...cram })),
    fileOf(personTaskHref(align, person, [cram]))
  );
  assert.equal(fileOf(personTaskHref(align, person, [bam, fastq])), undefined);
  assert.equal(fileOf(personTaskHref(annotate, person, [bam, vcf])), fileOf(personTaskHref(annotate, person, [vcf])));
  assert.ok(fileOf(personTaskHref(annotate, person, [bam, vcf])));
});

test("#2592: Convert preselects the only ready FASTQ on the person page", () => {
  const reads = file({ id: "reads", tag: "FASTQ", path: "/fixture/reads.fastq.bgz" });
  const unavailable = file({ id: "unavailable", tag: "FASTQ", status: "needs_fix" });
  const person: Person = { id: "p", name: "Pat", files: [reads, unavailable] };
  const convert = taskById("convert");
  assert.ok(convert);
  assert.equal(personTaskHref(convert, person, person.files), taskHref("convert", { person, file: reads }));
});

test("#2568: the HIrisPlex-S person task keeps its preferred alignment", () => {
  const hirisplex = taskById("hirisplex-s");
  assert.ok(hirisplex);
  const bam = file({ id: "bam", tag: "BAM" });
  const cram = file({ id: "cram", tag: "CRAM" });
  const vcf = file({ id: "vcf", tag: "VCF" });
  const person = { id: "p", name: "Pat", files: [bam, cram, vcf] } as Person;
  assert.equal(personTaskHref(hirisplex, person, person.files, bam), taskHref(hirisplex.id, { person, file: bam }));
});

test("#2301: cFASTA preselects the only usable file and leaves two usable choices open", () => {
  const cfasta = taskById("cfasta");
  assert.ok(cfasta);
  const bam = file({ id: "bam", tag: "BAM" });
  const missingReference = { ...bam, readiness: { catalog_reference: "missing" as const } };
  const gvcf = file({ id: "calls", tag: "gVCF", name: "calls.g.vcf.gz", path: "/fixture/calls.g.vcf.gz" });
  const person = { id: "p", name: "Pat", files: [missingReference, gvcf] } as Person;
  assert.equal(
    personTaskHref(cfasta, person, person.files, missingReference),
    taskHref(cfasta.id, { person, file: gvcf })
  );
  assert.equal(personTaskHref(cfasta, person, [bam, gvcf], bam), taskHref(cfasta.id, { person }));
});

test("#2324: cFASTA inputs unlock microarray, ancestry, check, health and cFASTA tasks", () => {
  const cfa = file({ id: "cfa", tag: "cFASTA", name: "sample.cfa.gz", path: "/fixture/sample.cfa.gz" });
  assert.deepEqual(
    topTasks([cfa], { health: false }).map(({ id }) => id),
    ["microarray", "haplogroups", "check", "cfasta", "relatives"]
  );
  assert.deepEqual(
    topTasks([cfa], { health: true }).map(({ id }) => id),
    ["microarray", "haplogroups", "check", "cfasta", "medicines", "relatives"]
  );
  for (const id of ["microarray", "haplogroups", "personal-report", "medicines", "gene", "pgs", "private-y", "roh"]) {
    const entry = taskById(id);
    assert.ok(entry?.kinds.includes("CFASTA"), `${id} must support CFASTA`);
  }
});

test("#2301: every reachable task operation has a curated recipe in all locales and keeps every schema field", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const api = apiSchema();
  const managed = new Set(["network", "allow_large_download", "download"]);
  const seen = new Map<string, { op: string; slug: string }>();
  for (const entry of tasks) {
    for (const part of entry.parts) {
      const tool = wrappedTool(part.tool);
      assert.ok(tool, `${entry.id}: missing tool ${part.tool}`);
      const ops = tool.slug === "scores" ? [scoresOp, ...partOps(part)] : partOps(part);
      for (const op of ops) seen.set(`${tool.slug}:${op}`, { op, slug: tool.slug });
    }
  }
  for (const locale of LOCALES) {
    setLocale(locale);
    for (const { op, slug } of seen.values()) {
      const curated = recipeFor(op, slug);
      assert.ok(curated, `${slug} / ${op} must have a curated recipe`);
      for (const [key, value] of [
        ["action", curated.action],
        ["output", curated.output],
        ["summary", curated.summary],
        ["lesson", curated.lesson],
      ] as const) {
        assert.ok(value.trim() && !value.startsWith("next."), `${slug}/${op} ${key} [${locale}]: ${value}`);
      }
    }
  }
  setLocale("en");
  for (const { op, slug } of seen.values()) {
    const spec = api[op];
    if (!spec) continue;
    const curated = recipeFor(op, slug);
    assert.ok(curated);
    const resolved = resolveRows({ properties: spec.fields, required: spec.required }, curated, op);
    const hidden = new Set(fileRecipeHidden(op));
    assert.deepEqual(
      resolved.map(({ name }) => name).sort(),
      Object.keys(spec.fields)
        .filter((name) => !managed.has(name) && !hidden.has(name))
        .sort(),
      `${slug}/${op}: curated form must keep every schema field accessible`
    );
  }
});

test("#2301: Phase 3 i18n leaves no #2301 i18n-ignore placeholders in de, fr, or pt-BR", () => {
  for (const locale of ["de", "fr", "pt-BR"] as const) {
    const raw = readFileSync(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url), "utf8");
    const placeholders = raw
      .split(/\r?\n/)
      .filter((line) => /#2301/.test(line) || (line.startsWith('"next.tasks.') && /i18n-ignore/.test(line)));
    assert.deepEqual(placeholders, [], `${locale} still has #2301 or next.tasks.* i18n-ignore placeholders`);
  }
});

test("#2301: Phase 3 cleanup removes legacy CLI-catalog group metadata while keeping search and compact ops", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");

  for (const entry of catalog) {
    assert.equal("group" in entry, false, `${entry.slug} must not carry legacy CLI-catalog group metadata`);
  }
  assert.equal(compactRecipes.size, 56);
  assert.equal(compactRecipes.has("reads/sort"), true);
  assert.equal(compactRecipes.has("lineage/y"), true);
  assert.equal(compactRecipes.has("call/small"), false);

  const vep = searchEntries("vep", [], [], true).find(({ key }) => key === "tool:vep");
  assert.equal(vep?.detail, taskById("annotate")?.name);
  assert.equal(vep?.href, "/next/task/annotate?tool=vep");
  const deepvariant = searchEntries("deepvariant", [], [], true).find(({ key }) => key === "tool:deepvariant");
  assert.equal(deepvariant?.detail, taskById("variants")?.name);
  assert.equal(deepvariant?.href, "/next/task/variants?tool=deepvariant");
});
