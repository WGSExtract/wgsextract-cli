import { ancestrySource, runFolder, supportsLineage } from "../guided/ancestry.ts";
import { acceptsDna, dnaRequest, defaultDnaOptions } from "../guided/dna-test.ts";
import { localPath } from "../guided/operations.ts";
import { jobHref } from "../jobs/format.ts";
import { orderPeople, type GenomeFile, type Person } from "../library.ts";
import { yDnaEligibility } from "../sample-sex.ts";
import { repairKey } from "../routes/library/repair-plan.ts";
import { text } from "../strings.ts";
import { batchText as t } from "./strings.ts";
import type { Estimate } from "../tools/api.ts";
import type { InputSchema, Params } from "../tools/schema.ts";
import type { BatchItem } from "./plan.ts";

interface Analysis {
  op: string;
  title: string;
  accepts: (file: GenomeFile, path: string) => boolean;
  needsIndex?: boolean;
  preferKnownBuild?: boolean;
  localDataNote?: string;
  ancestryPanel?: boolean;
  needsFasta: (path: string) => boolean;
  params: (input: string) => Params | undefined;
  resultHref: (id: string) => string;
}

const isAlignment = (path: string) => /\.(bam|cram)$/i.test(path);
const alignment = (_: GenomeFile, path: string) => isAlignment(path);
const isCram = (path: string) => /\.cram$/i.test(path);
const lineage = (line: "mt" | "y") => (_: GenomeFile, path: string) => supportsLineage(path, line);
const offline = (input: string) => ({ input, download: false });
const info = (input: string) => ({ input });

export const analyses: readonly Analysis[] = [
  {
    op: "qc/ancestry",
    get title() {
      return t.ancestry;
    },
    accepts: (file, path) =>
      ancestrySource(path) === "genome" ||
      (["RAW", "KIT"].includes(file.tag.toUpperCase()) && ancestrySource(path) === "kit"),
    needsIndex: true,
    ancestryPanel: true,
    needsFasta: isAlignment,
    params: offline,
    resultHref: jobHref,
  },
  {
    op: "lineage/mt-haplogroup",
    get title() {
      return t.mt;
    },
    accepts: lineage("mt"),
    needsIndex: true,
    needsFasta: isAlignment,
    get localDataNote() {
      return t.mtData;
    },
    params: offline,
    resultHref: jobHref,
  },
  {
    op: "lineage/y-haplogroup",
    get title() {
      return t.y;
    },
    accepts: lineage("y"),
    needsIndex: true,
    needsFasta: (path) => !/\.bam$/i.test(path),
    get localDataNote() {
      return t.yData;
    },
    params: offline,
    resultHref: jobHref,
  },
  {
    op: "info/coverage-sample",
    get title() {
      return t.coverage;
    },
    accepts: alignment,
    needsIndex: true,
    preferKnownBuild: true,
    needsFasta: isCram,
    params: info,
    resultHref: jobHref,
  },
  {
    op: "info",
    get title() {
      return t.fileInfo;
    },
    accepts: alignment,
    needsFasta: isCram,
    params: info,
    resultHref: jobHref,
  },
  {
    op: "microarray",
    get title() {
      return t.kits;
    },
    accepts: (_, path) => acceptsDna(path),
    needsIndex: true,
    needsFasta: acceptsDna,
    get localDataNote() {
      return t.kitData;
    },
    params: (input) => dnaRequest({ input, ...defaultDnaOptions }),
    resultHref: jobHref,
  },
];

function sourceProblem(analysis: Analysis, file: GenomeFile, path: string) {
  if (!localPath(path) || !analysis.accepts(file, path) || file.status === "being_made") return t.noCompatible;
  if (file.status === "online_only") return text.makeAvailableFirst(file.name);
  const yBlocked = yDnaEligibility(analysis.op, file).blocked;
  if (yBlocked) return yBlocked;
  if (file.readiness?.variant_problem) return file.readiness.variant_problem;
  if (analysis.needsIndex && isAlignment(path) && file.readiness?.index === "missing") return t.needsIndex;
}

export function currentAnalysisSource(analysis: Analysis, person: Person, item: BatchItem) {
  const input = item.eligibility.kind === "eligible" && item.eligibility.params.input;
  return (
    !person.removed &&
    typeof input === "string" &&
    person.files.some(
      (file) =>
        (file.location ?? file.path) === input &&
        repairKey(file) === item.sourceKey &&
        !sourceProblem(analysis, file, input)
    )
  );
}

function rank(file: GenomeFile, path: string) {
  return isAlignment(path) ? (file.readiness?.index === "present" ? 0 : 2) : ancestrySource(path) === "kit" ? 3 : 1;
}

export function analysisPeople(analysis: Analysis, people: Person[]) {
  return orderPeople(people.filter(({ removed }) => !removed)).map((person) => {
    let reason: string = person.files.length ? t.noCompatible : t.noFiles;
    const compatible = person.files
      .flatMap((file) => {
        const path = file.location ?? file.path;
        if (!path) return [];
        const problem = sourceProblem(analysis, file, path);
        if (problem) {
          if (problem !== t.noCompatible) reason = problem;
          return [];
        }
        return [{ path, file, name: file.name, person }];
      })
      .sort(
        (a, b) =>
          Number(analysis.needsFasta(a.path) && a.file.readiness?.catalog_reference === "missing") -
            Number(analysis.needsFasta(b.path) && b.file.readiness?.catalog_reference === "missing") ||
          rank(a.file, a.path) - rank(b.file, b.path) ||
          (analysis.preferKnownBuild ? Number(!!b.file.build) - Number(!!a.file.build) : 0) ||
          a.name.localeCompare(b.name) ||
          a.file.id.localeCompare(b.file.id)
      );
    const source = compatible[0];
    return {
      person,
      source,
      reason,
      warning: source && yDnaEligibility(analysis.op, source.file).unknown ? t.yUnknown : undefined,
    };
  });
}

export type AnalysisChoice = ReturnType<typeof analysisPeople>[number];

export function analysisItem(analysis: Analysis, { person, source, warning }: AnalysisChoice): BatchItem | undefined {
  if (!source) return;
  const params = analysis.params(source.path);
  if (!params) return;
  return {
    id: `${analysis.op}:${person.id}:${source.file.id}`,
    sourceKey: repairKey(source.file),
    label: source.name,
    person: { id: person.id, name: person.name },
    warning,
    resultHref: analysis.resultHref,
    eligibility: { kind: "eligible", op: analysis.op, params, creates: analysis.title },
  };
}

export function missingGenome(analysis: Analysis, { source }: AnalysisChoice, check: Estimate) {
  if (
    source &&
    analysis.needsFasta(source.path) &&
    source.file.readiness?.catalog_reference === "missing" &&
    check.diagnostics.some(({ code }) => code === "reference_unconfirmed")
  ) {
    return source.file.ref ?? undefined;
  }
}

export function analysisOutput(input: string, id: string, root?: string) {
  const folder = root?.replace(/^%USERPROFILE%(?=$|[/\\])/i, "~");
  if (!folder || !(localPath(folder) || /^~(?:[/\\]|$)/.test(folder))) return runFolder(input, id, "batch");
  const slash = /^[a-z]:|^~\\/i.test(folder) ? "\\" : "/";
  return `${folder.replace(/[/\\]+$/, "")}${slash}batch-${id}`;
}

// These fields affect transport, execution resources or where a result is saved, not the recipe.
const runControls = new Set(["network", "allow_large_download", "download", "outdir", "threads", "temp", "tempdir"]);
export function sameRecipe(expected: Params, saved: Record<string, unknown>, schema: InputSchema) {
  return [...new Set([...Object.keys(expected), ...Object.keys(saved)])].every((key) => {
    if (runControls.has(key)) return true;
    const defaultValue = schema.properties[key]?.default;
    return JSON.stringify(expected[key] ?? defaultValue ?? null) === JSON.stringify(saved[key] ?? defaultValue ?? null);
  });
}

export function currentResult(
  item: BatchItem,
  receipt: { op: string; params: Record<string, unknown>; current: boolean },
  schema: InputSchema
) {
  return (
    item.eligibility.kind === "eligible" &&
    receipt.current &&
    item.eligibility.op === receipt.op &&
    sameRecipe(item.eligibility.params, receipt.params, schema)
  );
}

export function analysisTotals(estimates: (Estimate | undefined)[]) {
  const total = (read: (value: Estimate) => number | null | undefined) =>
    estimates.reduce(
      (result, estimate) => {
        const value = estimate && read(estimate);
        if (typeof value === "number" && Number.isFinite(value) && value >= 0) {
          result.known += value;
          result.count += 1;
        } else result.unknown += 1;
        return result;
      },
      { known: 0, count: 0, unknown: 0 }
    );
  const time = { lower: 0, upper: 0, count: 0, unknown: 0 };
  for (const estimate of estimates) {
    switch (estimate?.wall_time_class) {
      case "under_hour":
        time.upper += 1;
        break;
      case "one_to_four_hours":
        time.lower += 1;
        time.upper += 4;
        break;
      case "over_four_hours":
        time.lower += 4;
        time.upper = Infinity;
        break;
      default:
        time.unknown += 1;
        continue;
    }
    time.count += 1;
  }
  return {
    output: total((estimate) => estimate.output_bytes),
    temp: total((estimate) => estimate.temp_bytes),
    time,
  };
}
