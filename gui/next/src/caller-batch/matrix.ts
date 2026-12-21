import type { BatchItem, BatchPlan } from "../batch/plan.ts";
import { childPath } from "../guided/convert.ts";
import { jobHref } from "../jobs/format.ts";
import { message } from "../locale.ts";
import { type Diagnostic, newJobId } from "../tools/api.ts";
import type { Params } from "../tools/schema.ts";

export const entrySlugs = new Set(["call-variants", "deepvariant", "gatk", "clair3"]);

export const columns = ["snp", "indel", "small", "cnv", "sv"] as const;
type VariantType = (typeof columns)[number];
type Cell = { id: string; op: string; type: VariantType; options?: Params };
type Caller = { name: string; gpu?: boolean; cells: Cell[] };

export const callers: Caller[] = [
  {
    name: "bcftools",
    cells: [
      {
        id: "bcftools-snp",
        op: "call/small",
        type: "snp",
        options: { caller: "bcftools", variants: "snp", reference_evidence: "none" },
      },
      {
        id: "bcftools-indel",
        op: "call/small",
        type: "indel",
        options: { caller: "bcftools", variants: "indel", reference_evidence: "none" },
      },
    ],
  },
  {
    name: "DeepVariant",
    gpu: true,
    cells: [{ id: "deepvariant", op: "call/small", type: "small", options: { caller: "deepvariant" } }],
  },
  {
    name: "GATK HaplotypeCaller",
    gpu: true,
    cells: [{ id: "gatk", op: "call/small", type: "small", options: { caller: "gatk" } }],
  },
  {
    name: "Clair3",
    gpu: true,
    cells: [{ id: "clair3", op: "call/small", type: "small", options: { caller: "clair3" } }],
  },
  {
    name: "FreeBayes",
    cells: [{ id: "freebayes", op: "call/small", type: "small", options: { caller: "freebayes" } }],
  },
  {
    name: "Delly",
    cells: [
      { id: "delly-cnv", op: "call/cnv", type: "cnv" },
      { id: "delly-sv", op: "call/sv", type: "sv", options: { caller: "delly" } },
    ],
  },
  { name: "Sniffles", cells: [{ id: "sniffles", op: "call/sv", type: "sv", options: { caller: "sniffles" } }] },
  { name: "pbsv", cells: [{ id: "pbsv", op: "call/sv", type: "sv", options: { caller: "pbsv" } }] },
];

const variantTypeKeys = {
  snp: "next.callers.type.snp",
  indel: "next.callers.type.indel",
  small: "next.callers.type.small",
  cnv: "next.callers.type.cnv",
  sv: "next.callers.type.sv",
};
const variantTypeTooltipKeys = {
  snp: "next.callers.type.snp.tooltip",
  indel: "next.callers.type.indel.tooltip",
  small: "next.callers.type.small.tooltip",
  cnv: "next.callers.type.cnv.tooltip",
  sv: "next.callers.type.sv.tooltip",
};
export const variantType = (type: VariantType) => message(variantTypeKeys[type]);
export const variantTypeTooltip = (type: VariantType) => message(variantTypeTooltipKeys[type]);
export const cellLabel = (caller: Caller, cell: Cell) => `${caller.name} · ${variantType(cell.type)}`;

export interface Candidate {
  cell: Cell;
  label: string;
  id: string;
  params: Params;
}

export interface CallerCheck {
  candidate: Candidate;
  ready: boolean;
  diagnostics: Diagnostic[];
}

export function candidatesFor(
  available: ReadonlyMap<string, unknown>,
  input: string,
  reference: string,
  folder: string,
  gpu: ReadonlySet<string>
): Candidate[] {
  return callers.flatMap((caller) =>
    caller.cells
      .filter((cell) => available.has(cell.op))
      .map((cell) => {
        const id = newJobId();
        return {
          cell,
          id,
          label: cellLabel(caller, cell),
          params: {
            input,
            ...(reference ? { ref: reference } : {}),
            ...(folder ? { outdir: childPath(folder, `${cell.id}-${id}`) } : {}),
            network: "off",
            ...cell.options,
            ...(caller.gpu ? { gpu: gpu.has(cell.id) } : {}),
          },
        };
      })
  );
}

export function callerPlan(label: string, checks: CallerCheck[]): BatchPlan {
  const items: BatchItem[] = checks.map(({ candidate, diagnostics }) => ({
    id: candidate.cell.id,
    sourceKey: String(candidate.params.input),
    label: candidate.label,
    warning: diagnostics
      .filter(({ severity }) => severity === "warning")
      .map(({ message: warning }) => warning)
      .join(" "),
    resultHref: jobHref,
    eligibility: {
      kind: "eligible",
      op: candidate.cell.op,
      params: candidate.params,
      jobId: candidate.id,
      creates: message("next.callers.output"),
    },
  }));
  return {
    title: message("next.callers.reviewTitle"),
    explanation: message("next.callers.reviewExplanation"),
    ungroupedLabel: label,
    activity: message("next.callers.progress"),
    durableCallers: true,
    items,
  };
}
