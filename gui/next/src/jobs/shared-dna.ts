import { isRecord } from "../json.ts";
import type { Person } from "../library.ts";
import { pathKey } from "./subjects.ts";
import { tsvNumber, tsvRows } from "./tsv.ts";

export const sharedDnaOp = "qc/segments";

export interface SharedSegment {
  chromosome: string;
  start: number;
  end: number;
  mb: number;
  cm: number;
  /** Positions called in both people, including tolerated mismatches. */
  positions: number;
}

export interface SharedChromosome {
  name: string;
  length: number;
  /** Whether any of its positions were called in both people. */
  compared: boolean;
  segments: SharedSegment[];
  mb: number;
  cm: number;
}

const numberAt = (record: unknown, key: string) => {
  const value = isRecord(record) ? record[key] : undefined;
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
};
const textAt = (record: unknown, key: string) => {
  const value = isRecord(record) ? record[key] : undefined;
  return typeof value === "string" && value ? value : undefined;
};
const total = (values: readonly number[]) => values.reduce((sum, value) => sum + value, 0);

export const chromosomeLabel = (name: string) => name.replace(/^chr/i, "");

/** The saved segment table, longest first, or undefined when it can't be read. */
function sharedSegments(text?: string): SharedSegment[] | undefined {
  return tsvRows(text, ["chromosome", "start", "end", "length_mb", "length_cm"])
    ?.flatMap((row) => {
      const chromosome = row.get("chromosome");
      const start = tsvNumber(row, "start");
      const end = tsvNumber(row, "end");
      const mb = tsvNumber(row, "length_mb");
      const cm = tsvNumber(row, "length_cm");
      if (!chromosome || start === undefined || end === undefined || mb === undefined || cm === undefined) return [];
      const positions = total(["full", "half", "mismatch"].map((key) => tsvNumber(row, key) ?? 0));
      return [{ chromosome, start, end, mb, cm, positions }];
    })
    .sort((a, b) => b.cm - a.cm);
}

/** What the result page shows, from the table and summary the comparison saved. */
export function sharedDna(saved?: { segments?: string; summary?: unknown }) {
  const segments = sharedSegments(saved?.segments);
  const summary = saved?.summary;
  const cm = numberAt(summary, "segment_total_cm");
  const mb = numberAt(summary, "segment_total_mb");
  if (!segments || !isRecord(summary) || cm === undefined || mb === undefined) return;
  const analogue = summary.chromato_style;
  const analogues = isRecord(analogue) ? analogue.per_chromosome_mb : undefined;
  // Results saved before the summary recorded chromosome lengths have no chart.
  const lengths = isRecord(summary.chromosome_lengths) ? Object.keys(summary.chromosome_lengths) : [];
  const chromosomes = lengths.flatMap((name): SharedChromosome[] => {
    const length = numberAt(summary.chromosome_lengths, name);
    if (!length) return [];
    const own = segments.filter(({ chromosome }) => chromosome === name).sort((a, b) => a.start - b.start);
    return [
      {
        name,
        length,
        compared: numberAt(analogues, name) !== undefined,
        segments: own,
        mb: total(own.map((segment) => segment.mb)),
        cm: total(own.map((segment) => segment.cm)),
      },
    ];
  });
  const inputs = (Array.isArray(summary.inputs) ? summary.inputs : []).map((input: unknown) => ({
    path: textAt(input, "input"),
    microarray: textAt(input, "type") === "microarray",
  }));
  const { thresholds } = summary;
  return {
    segments,
    chromosomes,
    cm,
    mb,
    cmModel: textAt(summary, "cm_model"),
    build: textAt(summary, "build"),
    called: total(["full_matches", "half_matches", "mismatches"].map((key) => numberAt(summary, key) ?? 0)),
    unknown: numberAt(summary, "unknown_sites") ?? 0,
    chromatoMb: numberAt(analogue, "total_mb"),
    inputs,
    limits: {
      cm: numberAt(thresholds, "min_cm"),
      mb: numberAt(thresholds, "min_mb"),
      snps: numberAt(thresholds, "min_snps"),
      block: numberAt(thresholds, "block_size"),
      gap: numberAt(thresholds, "max_gap"),
    },
  };
}

/** The Library person each compared file belongs to, where exactly one does. */
export function sharedDnaPeople(inputs: readonly { path?: string }[], people: readonly Person[]) {
  return inputs.map(({ path }) => {
    if (!path) return;
    const owners = people.filter(({ files }) =>
      files.some((file) => [file.location, file.path].some((own) => own && pathKey(own) === pathKey(path)))
    );
    return owners.length === 1 ? owners[0] : undefined;
  });
}
