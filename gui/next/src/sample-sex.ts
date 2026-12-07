import type { GenomeFile, Person } from "./library.ts";

export interface SexEvidence {
  value: string;
  method: string;
  confidence: string;
  declared: boolean;
}

export const yDnaOperations = new Set(["lineage/y-haplogroup", "lineage/y-str", "lineage/y-private"]);

export function sampleSex(person: Person): SexEvidence | undefined {
  if (person.sex_evidence) return person.sex_evidence;
  const facts = person.files.flatMap(({ sex_evidence }) => (sex_evidence ? [sex_evidence] : []));
  const declared = facts.filter((fact) => fact.declared);
  const credited = declared.length
    ? declared
    : facts.filter((fact) => fact.value !== "Unknown" && ["medium", "high"].includes(fact.confidence));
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

export function sexSource(fact?: SexEvidence) {
  return fact?.declared
    ? message("next.library.sex.declared")
    : fact?.value === "Unknown"
      ? fact.method
      : fact
        ? message("next.library.sex.method", { method: fact.method })
        : message("next.library.sex.noEvidence");
}

export function yDnaUnavailable(fact?: SexEvidence) {
  const reason = noYChromosome(fact);
  return reason ? message("next.library.sex.yUnavailable", { reason }) : undefined;
}

function noYChromosome(fact?: SexEvidence) {
  if (fact?.value !== "Female" || (!fact.declared && !["medium", "high"].includes(fact.confidence))) return;
  return message("next.library.sex.noY", { source: sexSource(fact) });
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
  return { unknown: fact?.value !== "Male" || (!fact.declared && !["medium", "high"].includes(fact.confidence)) };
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
  if (job.op !== "lineage/y-haplogroup") return;
  if (person && job.result?.metrics?.vcf_multisample === true) return message("next.library.sex.multisample");
  if (yResultForceNote(job)) return;
  const source = file?.y_sex_evidence ?? file?.sex_evidence;
  if (source?.value === "Male" && (source.declared || ["medium", "high"].includes(source.confidence))) return;
  const reason = noYChromosome(source) ?? noYChromosome(person && sampleSex(person));
  if (reason) {
    return message("next.library.sex.notMeaningful", {
      reason: reason[0].toLocaleLowerCase(activeLocale()) + reason.slice(1),
    });
  }
}

export function maternalTool(
  person?: Pick<Person, "id" | "name"> | string | null,
  file?: Pick<GenomeFile, "id" | "name"> | string | null
) {
  const segments = ["tools", "mt-haplogroup"];
  if (person) {
    segments.push(encodeURIComponent(personLinkSlug(person)));
    if (file) segments.push(encodeURIComponent(fileLinkSlug(file)));
  } else if (file) {
    segments.push("unassigned", encodeURIComponent(fileLinkSlug(file)));
  }
  return routeHref(segments.join("/"));
}
import { activeLocale, message } from "./locale.ts";
import { fileLinkSlug, personLinkSlug, routeHref } from "./router.ts";
