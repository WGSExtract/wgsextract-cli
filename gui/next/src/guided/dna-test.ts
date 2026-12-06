import { message } from "../locale.ts";
import type { GenomeFile, TerminalJobStatus } from "../library.ts";
import { localPath, type Parameters } from "./operations.ts";

export const destinations = [
  {
    key: "all",
    get name() {
      return message("next.data.dna-test.gedmatch-combinedkit-v5");
    },
    get description() {
      return message("next.data.dna-test.current-combined-marker-set-including-targets");
    },
  },
  {
    key: "myheritage",
    get name() {
      return message("next.data.dna-test.myheritage");
    },
    get description() {
      return message("next.data.dna-test.chip-version-selected-in-more-options");
    },
  },
  {
    key: "ftdna_v3",
    get name() {
      return message("next.data.dna-test.familytreedna-v3");
    },
    get description() {
      return message("next.data.dna-test.family-finder-file-layout");
    },
  },
  {
    key: "livingdna_v2",
    get name() {
      return message("next.data.dna-test.living-dna-v2");
    },
    get description() {
      return message("next.data.dna-test.living-dna-raw-data-layout");
    },
  },
  {
    key: "23andme_v5",
    get name() {
      return message("next.data.dna-test.andme-v5");
    },
    get description() {
      return message("next.data.dna-test.for-tools-that-read-a-andme");
    },
  },
  {
    key: "ancestry_v2",
    get name() {
      return message("next.data.dna-test.ancestrydna-v2");
    },
    get description() {
      return message("next.data.dna-test.for-tools-that-read-an-ancestrydna");
    },
  },
] as const;

export const chips = [
  {
    value: "myheritage_v2",
    get name() {
      return message("next.data.dna-test.myheritage-v2-gsa");
    },
  },
  {
    value: "myheritage_v3",
    get name() {
      return message("next.data.dna-test.myheritage-v3");
    },
  },
  {
    value: "myheritage_v1",
    get name() {
      return message("next.data.dna-test.myheritage-v1");
    },
  },
] as const;

type Destination = (typeof destinations)[number]["key"];
export type Chip = (typeof chips)[number]["value"];
export interface DnaOptions {
  input: string;
  selected: Destination[];
  chip: Chip;
  strand: "" | "keep" | "no-call";
  quality?: number | null;
  depth?: number | null;
  reasons: boolean;
  sample: string;
  reference?: string;
}

export type DnaExportOptions = Omit<DnaOptions, "input">;
export const defaultDnaOptions: DnaExportOptions = {
  selected: ["all", "myheritage"],
  chip: "myheritage_v2",
  strand: "",
  reasons: false,
  sample: "",
  reference: "",
};
export type DnaAttempt = { id: string; params: Parameters; options: DnaExportOptions };
export type DnaSubmission = { options: DnaExportOptions } & (
  | ({ state: "pending" | "uncertain" | "checking" | "resend" } & DnaAttempt)
  | { state: "submitted"; id: string; terminal?: TerminalJobStatus }
  | { state: "rejected"; pathNotAllowed: boolean }
);

export const isVcf = (path: string) => /\.(?:vcf(?:\.(?:gz|bgz))?|bcf)$/i.test(path.trim());
export const acceptsDna = (path: string) => isVcf(path) || /\.(?:bam|cram)$/i.test(path.trim());
export const dnaSourcePath = (file: GenomeFile) => file.location ?? file.path;

export function dnaRequest(options: DnaOptions): Parameters | undefined {
  const { input, selected, chip, strand, quality, depth, reasons, sample, reference } = options;
  if (!selected.length || !localPath(input) || !acceptsDna(input)) return;
  if (reference?.trim() && !localPath(reference)) return;
  if ([quality, depth].some((value) => value != null && (!Number.isSafeInteger(value) || value < 0))) return;
  const params: Parameters = {
    input: input.trim(),
    formats: destinations
      .filter(({ key }) => selected.includes(key))
      .map(({ key }) => (key === "myheritage" ? chip : key))
      .join(","),
    download: false,
    call_reasons: reasons,
  };
  if (strand) params.strand_ambiguous = strand;
  if (quality != null) params.min_gq = quality;
  if (depth != null) params.min_dp = depth;
  if (reference?.trim()) params.ref = reference.trim();
  if (sample.trim() && isVcf(input)) params.sample = sample.trim();
  return params;
}
