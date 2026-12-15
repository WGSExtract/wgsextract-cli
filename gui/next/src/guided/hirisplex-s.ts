import { isStringArray } from "../json.ts";
import type { SubmissionOrigin } from "../jobs/origin.ts";
import type { TerminalJobStatus } from "../library.ts";
import { collectParams, type InputSchema } from "../tools/schema.ts";
import { acceptsDna, isVcf } from "./dna-test.ts";
import { localPath, type Parameters } from "./operations.ts";

export const hirisplexTask = "hirisplex-s";
export const hirisplexOp = "extract/hirisplex-s";
export const hirisplexBuilds = ["GRCh37", "GRCh38", "CHM13v2.0"] as const;

export const hirisplexVcf = (path: string) => isVcf(path) || /\.gvcf(?:\.(?:gz|bgz))?$/i.test(path.trim());
export const hirisplexAlignment = (path: string) => /\.(?:bam|cram)$/i.test(path.trim());
export const acceptsHirisPlex = (path: string) =>
  acceptsDna(path) || hirisplexVcf(path) || /\.(?:(?:txt|csv|tsv|raw)(?:\.gz)?|zip)$/i.test(path.trim());

export type HirisPlexAttempt = { id: string; params: Parameters; origin: SubmissionOrigin };

export type HirisPlexSubmission =
  | { state: "pending" }
  | (HirisPlexAttempt & { state: "uncertain" | "checking" | "retryable"; checkFailed?: boolean })
  | { state: "rejected"; code?: string; field?: string; path?: string }
  | { state: "submitted"; id: string; terminal?: TerminalJobStatus };

type ExportOptions = {
  outdir: string;
  ref: string;
  build: string;
  sample: string;
  minDepth: string;
};

export function hirisplexRequest(
  schema: InputSchema | undefined,
  input: string,
  { outdir, ref, build, sample, minDepth }: ExportOptions
): Parameters | undefined {
  if (!schema || !localPath(input) || !acceptsHirisPlex(input)) return;
  const { properties } = schema;
  const alignment = hirisplexAlignment(input);
  const variants = hirisplexVcf(input);
  if (properties.outdir && outdir.trim() && !localPath(outdir)) return;
  if (properties.ref && alignment && ref.trim() && !localPath(ref)) return;
  if (properties.build && build && !hirisplexBuilds.some((value) => value === build)) return;
  const depth = properties.min_dp && (alignment || variants) ? minDepth.trim() : "";
  if (depth && (!/^\d+$/.test(depth) || (alignment && Number(depth) > 250))) return;
  const { params, errors } = collectParams(
    schema,
    {
      input: input.trim(),
      network: "off",
      outdir: outdir.trim(),
      build,
      ref: alignment ? ref.trim() : "",
      sample: variants ? sample.trim() : "",
      min_dp: depth,
    },
    hirisplexOp
  );
  if (Object.keys(errors).length || typeof params.input !== "string" || params.network !== "off") return;
  return { ...params };
}

export function hirisplexCoverage(result: { metrics?: Record<string, unknown>; details?: Record<string, unknown> }) {
  const called = result.metrics?.called_markers;
  const total = result.metrics?.total_markers;
  const missing = result.details?.missing_markers;
  const low = result.details?.low_coverage_markers;
  if (
    typeof called === "number" &&
    Number.isSafeInteger(called) &&
    called >= 0 &&
    typeof total === "number" &&
    Number.isSafeInteger(total) &&
    total > 0 &&
    isStringArray(missing) &&
    isStringArray(low) &&
    called + missing.length + low.length === total
  )
    return { called, total, missing, low };
}
