import type { GenomeFile, Person } from "../library.ts";
import { fileName, pathKey } from "./subjects.ts";

const cliLabels = {
  "same person": "same",
  "parent-child": "parent",
  "full siblings": "siblings",
  "second-degree": "second",
  "third-degree": "third",
  unrelated: "unrelated",
  "too few shared sites": "lowSites",
  "uncertain: a VCF's called sites only": "calledOnly",
} as const;

type Estimate = (typeof cliLabels)[keyof typeof cliLabels] | "unknown";
type TsvRow = Map<string, string>;
type Sex = "male" | "female";

function rows(text: string | undefined, required: string[]): TsvRow[] | undefined {
  const lines = text?.trimStart().split(/\r?\n/);
  const header = lines?.shift()?.replace(/^#/, "").split("\t");
  if (!lines || !header || !required.every((key) => header.includes(key))) return;
  return lines.flatMap((line) => {
    if (!line) return [];
    const cells = line.split("\t");
    return cells.length === header.length ? [new Map(header.map((key, i) => [key, cells[i] ?? ""]))] : [];
  });
}

function number(row: TsvRow, key: string) {
  const value = row.get(key);
  if (value?.trim() && Number.isFinite(Number(value))) return Number(value);
}

export function relatednessSex(value?: string): Sex | undefined {
  if (value?.toLowerCase() === "male") return "male";
  if (value?.toLowerCase() === "female") return "female";
}

export function relatednessSamples(text?: string) {
  return rows(text, ["sample"])?.flatMap((row) => {
    const id = row.get("sample");
    if (!id) return [];
    const rawCounts = ["n_hom_ref", "n_het", "n_hom_alt"].map((key) => number(row, key));
    const count = rawCounts.every((count): count is number => count !== undefined)
      ? rawCounts.reduce((a, b) => a + b, 0)
      : undefined;
    return [
      {
        id,
        input: row.get("input") || undefined,
        sex: relatednessSex(row.get("sex")),
        recordedSex: relatednessSex(row.get("recorded_sex")),
        sites: number(row, "sites_genotyped") ?? count,
        depth: number(row, "depth_mean") ?? number(row, "gt_depth_mean"),
        calledOnly: row.get("called_sites_only") === "true",
        population: row.get("superpopulation") || undefined,
        probability: number(row, "superpopulation_probability"),
      },
    ];
  });
}

export type RelatednessSample = NonNullable<ReturnType<typeof relatednessSamples>>[number];

// Mirror ancestry/relate.py for native somalier tables. Prefer the CLI's unrounded estimate and flag when saved.
function classify(coefficient?: number, ibs0?: number, sites?: number, calledOnly = false): Estimate {
  if (sites !== undefined && sites < 500) return "lowSites";
  if (calledOnly) return "calledOnly";
  if (coefficient === undefined || sites === undefined) return "unknown";
  if (coefficient >= 0.75) return "same";
  if (coefficient >= 0.375) return ibs0 === undefined ? "unknown" : ibs0 / sites < 0.01 ? "parent" : "siblings";
  if (coefficient >= 0.1875) return "second";
  if (coefficient >= 0.09) return "third";
  return "unrelated";
}

export function relatednessPairs(text?: string, samples: readonly RelatednessSample[] = []) {
  const calledOnly = new Set(samples.filter((sample) => sample.calledOnly).map((sample) => sample.id));
  return rows(text, ["sample_a", "sample_b", "relatedness"])
    ?.flatMap((row) => {
      const a = row.get("sample_a");
      const b = row.get("sample_b");
      if (!a || !b) return [];
      const coefficient = number(row, "relatedness");
      const ibs0 = number(row, "ibs0");
      const sites = number(row, "shared_sites") ?? number(row, "n");
      const saved = row.get("relationship");
      const estimate =
        saved && Object.hasOwn(cliLabels, saved)
          ? cliLabels[saved as keyof typeof cliLabels]
          : classify(coefficient, ibs0, sites, calledOnly.has(a) || calledOnly.has(b));
      const baseline = number(row, "expected_relatedness");
      const expected = baseline !== undefined && baseline >= 0 ? baseline : undefined;
      const compared =
        expected !== undefined &&
        coefficient !== undefined &&
        !["lowSites", "calledOnly", "unknown"].includes(estimate);
      const mismatch =
        compared &&
        (row.has("flagged") ? row.get("flagged") === "true" : Math.abs(coefficient - expected) > 0.1 + Number.EPSILON);
      return [
        {
          a,
          b,
          coefficient,
          estimate,
          ibs0,
          ibs2: number(row, "ibs2"),
          sites,
          concordance: number(row, "hom_concordance"),
          expected,
          compared,
          mismatch,
        },
      ];
    })
    .sort((a, b) => (b.coefficient ?? -Infinity) - (a.coefficient ?? -Infinity));
}

export function relatednessPeople(
  samples: readonly { id: string; input?: string }[],
  people: readonly Person[],
  paths: readonly string[]
) {
  const inputs = new Set(paths.map(pathKey));
  const files = people.flatMap((person) =>
    person.files.flatMap((file) => {
      const key = file.path && pathKey(file.path);
      return key ? [{ key, person, file }] : [];
    })
  );
  const count = new Map<string, number>();
  for (const { input } of samples) {
    if (input) count.set(pathKey(input), (count.get(pathKey(input)) ?? 0) + 1);
  }
  const result = new Map<string, { person: Person; file: GenomeFile }>();
  for (const { id, input } of samples) {
    const key = input && pathKey(input);
    // One joint VCF can contain several people; ownership of the file doesn't resolve its sample IDs.
    if (key && count.get(key) !== 1) continue;
    const matches = files.filter((entry) =>
      key
        ? entry.key === key
        : inputs.has(entry.key) &&
          fileName(entry.key).replace(/\.(?:bam|cram|(?:g\.)?vcf(?:\.gz)?|somalier)$/i, "") ===
            (/^[a-z]:\//i.test(entry.key) ? id.toLowerCase() : id)
    );
    const match = matches[0];
    if (match && matches.every(({ person }) => person.id === match.person.id)) result.set(id, match);
  }
  return result;
}
