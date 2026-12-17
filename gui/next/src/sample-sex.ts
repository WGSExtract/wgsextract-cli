import { isYSexBlockingConfidence, yDnaSexGatePolicy } from "../../app/shared/policy.ts";
import type { GenomeFile, Person } from "./library.ts";
import { activeLocale, message } from "./locale.ts";
import { toolTaskHref } from "./tasks/routes.ts";

export interface SexEvidence {
  value: string;
  method: string;
  confidence: string;
  declared: boolean;
}

const ySexGate = yDnaSexGatePolicy();
export const yDnaOperations = new Set(ySexGate.block_unless_forced_operations);

export function sampleSex(person: Person): SexEvidence | undefined {
  if (person.sex_evidence) return person.sex_evidence;
  const facts = person.files.flatMap(({ sex_evidence }) => (sex_evidence ? [sex_evidence] : []));
  const declared = facts.filter((fact) => fact.declared);
  const credited = declared.length
    ? declared
    : facts.filter((fact) => fact.value !== "Unknown" && isYSexBlockingConfidence(fact.confidence, fact.declared));
  if (new Set(credited.map((fact) => fact.value)).size > 1) {
    return {
      value: "Unknown",
      method: message("next.library.sex.disagreement"),
      confidence: "low",
      declared: false,
    };
  }
  return credited[0] ?? (facts.length === 1 ? facts[0] : undefined);
}

function cleanNestedParens(text: string): string {
  // Avoid awkward double parentheses like "(from ... (screening))" when wrapped in "(...)".
  return text.replace(/\s*\(([^()]+)\)\s*$/, " — $1");
}

export function sexSource(fact?: SexEvidence) {
  return fact?.declared
    ? message("next.library.sex.declared")
    : fact?.value === "Unknown"
      ? cleanNestedParens(fact.method)
      : fact
        ? message("next.library.sex.method", { method: cleanNestedParens(fact.method) })
        : message("next.library.sex.noEvidence");
}

export function yDnaUnavailable(fact?: SexEvidence) {
  const reason = noYChromosome(fact);
  return reason ? message("next.library.sex.yUnavailable", { reason }) : undefined;
}

function noYChromosome(fact?: SexEvidence) {
  if (fact?.value !== "Female" || !isYSexBlockingConfidence(fact.confidence, fact.declared)) return;
  return fact.declared
    ? message("next.library.sex.declaredFemale")
    : message("next.library.sex.noY", { source: sexSource(fact) });
}

export function yDnaEligibility(
  op: string,
  file?: GenomeFile,
  force = false
): {
  blocked?: string;
  warning?: string;
  unknown?: boolean;
} {
  if (!yDnaOperations.has(op)) return {};
  const fact = file?.y_sex_evidence ?? file?.sex_evidence;
  const blocked = yDnaUnavailable(fact);
  if (blocked) return force ? { warning: message("next.library.sex.forceWarning", { reason: blocked }) } : { blocked };
  return { unknown: fact?.value !== "Male" || !isYSexBlockingConfidence(fact.confidence, fact.declared) };
}

export interface YResultJob {
  op: string;
  params?: Record<string, unknown>;
  y_sex_override?: boolean;
  result?: { metrics?: Record<string, unknown>; provenance?: { params?: Record<string, unknown> } } | null;
}

export function yResultForceNote(job?: YResultJob) {
  if (!job || !yDnaOperations.has(job.op)) return;
  const force = job.params?.force ?? job.y_sex_override ?? job.result?.provenance?.params?.force;
  if (force === true) return message("next.library.sex.forced");
}

export function historicYResultNotice(job: YResultJob, person?: Person, file?: GenomeFile) {
  if (job.op !== "lineage/y") return;
  if (person && job.result?.metrics?.vcf_multisample === true) return message("next.library.sex.multisample");
  if (yResultForceNote(job)) return;
  const source = file?.y_sex_evidence ?? file?.sex_evidence;
  if (source?.value === "Male" && isYSexBlockingConfidence(source.confidence, source.declared)) return;
  const reason = noYChromosome(source) ?? noYChromosome(person && sampleSex(person));
  if (reason) {
    return message("next.library.sex.notMeaningful", {
      reason: reason.slice(0, 1).toLocaleLowerCase(activeLocale()) + reason.slice(1),
    });
  }
}

export function maternalTool(
  person?: Pick<Person, "id" | "name"> | string | null,
  file?: Pick<GenomeFile, "id" | "name"> | string | null
) {
  return toolTaskHref("mt-haplogroup", { person, file });
}
