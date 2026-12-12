import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  ancestryRows,
  ancestrySource,
  reportedPopulations,
  reportedYMarkerCount,
  runFolder,
  supportsLineage,
} from "../src/guided/ancestry.ts";
import { ancestryColour } from "../src/guided/ancestry-colours.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { historicYResultNotice, yResultForceNote } from "../src/sample-sex.ts";
import { preferredLineage, yMarkerEvidence } from "../src/y-result.ts";

test("#2102: archived lineage prefers an attributable result and distinguishes a forced run from a female source", () => {
  const person: Person = { id: "fixture", name: "Fixture", files: [] };
  const file: GenomeFile = {
    id: "reads",
    name: "reads.bam",
    tag: "BAM",
    size_gb: 1,
    status: "ready",
    y_sex_evidence: { value: "Female", method: "chrX/chrY depth", confidence: "medium", declared: false },
  };
  const job = { op: "lineage/y", result: { metrics: { haplogroup: "R1b-L21" } } };
  const questionable = { job, file };
  const forced = { job: { ...job, params: { force: true } }, file };
  assert.match(historicYResultNotice(job, person, file) ?? "", /Not meaningful/);
  assert.equal(preferredLineage([questionable], person, true), undefined);
  assert.equal(preferredLineage([questionable], person), questionable);
  assert.equal(preferredLineage([questionable, forced], person), forced);
  assert.equal(historicYResultNotice(forced.job, person, file), undefined);
  assert.equal(yResultForceNote(forced.job), "Run with Force (sex check overridden)");
});

test("registered RAW kits are selectable without offering haplogroups", () => {
  const kit = "/data/DNA-test.RAW.gz";
  assert.equal(ancestrySource(kit), "kit");
  assert.equal(supportsLineage(kit, "y"), false);
  assert.equal(supportsLineage(kit, "mt"), false);
});

test("#2324: dFASTA files are genome ancestry sources supporting Y and mtDNA lineage", () => {
  for (const path of ["/data/sample.dfna", "/data/sample.dfna.gz", "/data/sample.dfna.bgz"]) {
    assert.equal(ancestrySource(path), "genome", path);
    assert.equal(supportsLineage(path, "y"), true, path);
    assert.equal(supportsLineage(path, "mt"), true, path);
  }
});

test("ancestry shows only proportions reported for the selected level, without invented intervals", () => {
  const metrics = {
    ancestry_k7_west: 0.6,
    ancestry_k7_west_lower: 0.4,
    ancestry_k7_west_upper: 0.7,
    ancestry_k7_east: 0.4,
    ancestry_k7_east_lower: 0.3,
    ancestry_k7_invalid: 1.1,
    ancestry_k12_west: 0.5,
  };
  assert.deepEqual(ancestryRows(metrics, 7), [
    { key: "ancestry_k7_west", label: "west", share: 0.6, interval: [0.4, 0.7] },
    { key: "ancestry_k7_east", label: "east", share: 0.4, interval: [] },
  ]);
  assert.deepEqual(ancestryRows(metrics, 12), [{ key: "ancestry_k12_west", label: "west", share: 0.5, interval: [] }]);
});

test("ancestry colours follow the reported region when two people's shares sort differently", () => {
  const alex = ancestryRows(
    {
      ancestry_k7_european: 0.468,
      ancestry_k7_middle_eastern: 0.372,
      ancestry_k7_central_and_south_asian: 0.135,
      ancestry_k7_indigenous_american: 0.023,
    },
    7
  );
  const riley = ancestryRows(
    {
      ancestry_k7_middle_eastern: 0.45,
      ancestry_k7_european: 0.275,
      ancestry_k7_central_and_south_asian: 0.271,
      ancestry_k7_indigenous_american: 0.002,
    },
    7
  );
  const colours = (rows: typeof alex) => Object.fromEntries(rows.map(({ key }) => [key, ancestryColour(key)]));
  assert.equal(alex[0]?.label, "european");
  assert.equal(riley[0]?.label, "middle eastern");
  assert.deepEqual(colours(alex), colours(riley));
  assert.equal(new Set(Object.values(colours(alex))).size, 4);
  assert.equal(ancestryColour("ancestry_k7_new_component"), ancestryColour("ancestry_k12_new_component"));
});

test("regional components have distinct shades that stay in their reference region's hue family", () => {
  const families = {
    sub_saharan_african: [
      "west_central_and_east_african",
      "west_african_senegambia",
      "central_and_southern_african_forager",
    ],
    indigenous_american: ["indigenous_american_north_and_central", "indigenous_american_amazonian"],
    central_and_south_asian: ["south_asian", "central_asian_and_iranian_plateau"],
    east_asian: ["southeast_asian", "northeast_asian"],
    european: ["northern_european"],
    middle_eastern: ["middle_eastern_and_mediterranean"],
    oceanian: ["oceanian"],
  };
  const unknown = ancestryColour("ancestry_k12_future_component");
  const continental = new Set([unknown]);
  const regional = new Set([unknown]);
  for (const [parent, children] of Object.entries(families)) {
    const parentColour = ancestryColour(`ancestry_k7_${parent}`);
    assert.ok(!continental.has(parentColour), parent);
    continental.add(parentColour);
    for (const child of children) {
      const childColour = ancestryColour(`ancestry_k12_${child}`);
      assert.ok(childColour.includes(parentColour), child);
      assert.ok(!regional.has(childColour), child);
      regional.add(childColour);
    }
  }
});

test("#2349: the regional view lists named regions, not the reference file's version", () => {
  const metrics = {
    ancestry_regions_version: 1,
    ancestry_regions_italian: 0.3,
    ancestry_regions_italian_lower: 0.2,
    ancestry_regions_italian_upper: 0.4,
    ancestry_regions_levantine: 0.7,
    ancestry_k7_european: 1,
  };
  assert.deepEqual(ancestryRows(metrics, "regions"), [
    { key: "ancestry_regions_levantine", label: "levantine", share: 0.7, interval: [] },
    { key: "ancestry_regions_italian", label: "italian", share: 0.3, interval: [0.2, 0.4] },
  ]);
  assert.deepEqual(ancestryRows({ ancestry_regions_version: 1 }, "regions"), []);
});

test("#2355: every region of the reference panel has its own colour in both themes", () => {
  const tokens = readFileSync(fileURLToPath(new URL("../src/styles/v2-tokens.css", import.meta.url)), "utf8");
  const colours = readFileSync(fileURLToPath(new URL("../src/guided/ancestry-colours.ts", import.meta.url)), "utf8");
  const keys = [...colours.matchAll(/"(ancestry_regions_[a-z0-9_]+)"/g)].flatMap((m) => (m[1] ? [m[1]] : []));
  assert.ok(keys.length >= 58, `expected the whole regions panel, got ${keys.length} regions`);
  assert.equal(new Set(keys).size, keys.length, "a region is listed twice");

  // Each region resolves to its own token, and every token is defined once per
  // theme: a region keeps one colour across people and results, and the two
  // themes never disagree about which regions exist.
  const swatches = keys.map((key) => ancestryColour(key));
  assert.equal(new Set(swatches).size, keys.length, "two regions share a colour");
  for (const theme of ["light", "dark"]) {
    const block = tokens.match(new RegExp(`\\[data-theme="${theme}"\\]\\s*\\{([\\s\\S]*?)\\n\\}`))?.[1];
    assert.ok(block, `no ${theme} theme block in v2-tokens.css`);
    const hexes = new Map<string, string>();
    for (const swatch of swatches) {
      const name: string = swatch.slice("var(".length, -1);
      const found: RegExpMatchArray | null = String(block).match(new RegExp(`${name}:\\s*(#[0-9a-f]{6})\\s*;`));
      const hex: string = found?.[1] ?? "";
      assert.ok(hex, `${name} is not defined in the ${theme} theme`);
      assert.equal(hexes.has(hex), false, `${name} repeats ${hex} in the ${theme} theme`);
      hexes.set(hex, name);
    }
  }

  // An unknown region, from a panel newer than this build, still renders.
  assert.equal(ancestryColour("ancestry_regions_future_region"), "var(--v2-ancestry-unknown)");
  // The K=7 and K=12 views keep the colours they had.
  assert.equal(ancestryColour("ancestry_k7_european"), "var(--v2-s1)");
  assert.equal(
    ancestryColour("ancestry_k12_west_african_senegambia"),
    "color-mix(in oklab, var(--v2-s5) 75%, var(--v2-ancestry-shade-ink))"
  );
});

test("#2355: the regional palette covers the reference panel's own table of regions", () => {
  // The panel builder's table is the source of truth for the names; the GUI
  // palette is generated from it by scripts/ancestry-region-colours.mjs, so
  // every region the builder knows must have a colour here.
  const panel = readFileSync(
    fileURLToPath(new URL("../../../scripts/ancestry_reference/regions.py", import.meta.url)),
    "utf8"
  );
  const names: string[] = [];
  for (const table of ["REGIONS", "NEW_REGIONS"]) {
    const head = `${table}: tuple[tuple[str, str, tuple[str, ...]], ...] = (`;
    const start = panel.indexOf(head);
    if (start < 0) continue;
    const body = panel.slice(start + head.length, panel.indexOf("\n)  # fmt: skip", start));
    for (const row of body.matchAll(/\(\s*"([^"]+)",\s*"([A-Z]{3})",/g)) if (row[1]) names.push(row[1]);
  }
  assert.ok(names.length >= 37, `expected the panel table, got ${names.length} regions`);
  const missing = names.filter(
    (name) =>
      ancestryColour(
        `ancestry_regions_${name
          .toLowerCase()
          .replace(/[^a-z0-9]+/g, "_")
          .replace(/^_+|_+$/g, "")}`
      ) === "var(--v2-ancestry-unknown)"
  );
  assert.deepEqual(missing, [], `regions with no colour: ${missing.join(", ")}`);
});

test("guided results use distinct output directories even beside the same source", () => {
  assert.equal(runFolder("/data/WGSEv6/reads.bam", "first"), "/data/WGSEv6/ancestry-first");
  assert.equal(runFolder("/data/WGSEv6/reads.bam", "second"), "/data/WGSEv6/ancestry-second");
  assert.equal(runFolder("C:\\genomes\\reads.bam", "first"), "C:\\genomes\\WGSEv6\\ancestry-first");
});

test("#1992: lineage only shows a valid marker count recorded for the displayed prediction", () => {
  const details = {
    predictions: [
      { Hg: "J1", Valid_markers: "30" },
      { Hg: "H1", Valid_markers: "not reported" },
    ],
  };
  assert.equal(reportedYMarkerCount(details, "J1"), 30);
  assert.equal(reportedYMarkerCount(details, "H1"), undefined);
  assert.equal(reportedYMarkerCount(details, "J2"), undefined);
});

test("#2117: Y evidence distinguishes path from final branch and preserves a recorded zero", () => {
  const evidence = yMarkerEvidence({
    path_derived_markers: 530,
    path_ancestral_markers: 0,
    terminal_derived_markers: 2,
    terminal_ancestral_markers: 0,
  });
  assert.equal(
    evidence.summary,
    "Supported by 530 derived markers along the path (0 ancestral); 2 on the final branch."
  );
  assert.equal(evidence.terminalAncestral, "On the final branch: 0 ancestral.");
});

test("#2117: missing Y evidence never becomes a zero or a warning", () => {
  const older = yMarkerEvidence({ qc_score: 1 });
  assert.deepEqual(older, { summary: "", terminalAncestral: undefined, few: false, conflict: false });
  const partial = yMarkerEvidence({
    path_derived_markers: null,
    path_ancestral_markers: 5,
    terminal_derived_markers: 1,
  });
  assert.equal(partial.summary, "Along the path: 5 ancestral. 1 derived marker on the final branch.");
  assert.equal(partial.few || partial.conflict, false);
  assert.equal(yMarkerEvidence({ path_derived_markers: 1 }).summary, "Supported by 1 derived marker along the path.");
});

test("#2117: sparse support and conflicting markers are independent flags with strict cutoffs", () => {
  for (const [derived, ancestral, few, conflict] of [
    [0, 0, true, false],
    [18, 2, true, false],
    [19, 3, true, true],
    [20, 0, false, false],
    [30, 10, false, true],
  ] as const) {
    const result = yMarkerEvidence({ path_derived_markers: derived, path_ancestral_markers: ancestral, qc1_score: 1 });
    assert.deepEqual([result.few, result.conflict], [few, conflict], `${derived} derived, ${ancestral} ancestral`);
  }
});

test("#1992: component populations come only from the saved reference panel at the displayed resolution", () => {
  const details = { reference_populations: { ancestry_k7_west_asia: ["A", "B"], ancestry_k12_west_asia: ["C"] } };
  assert.deepEqual(reportedPopulations(details, "ancestry_k7_west_asia"), ["A", "B"]);
  assert.deepEqual(reportedPopulations(details, "ancestry_k12_west_asia"), ["C"]);
  assert.deepEqual(reportedPopulations(details, "ancestry_k7_european"), []);
});
