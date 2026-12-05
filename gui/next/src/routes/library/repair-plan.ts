import type { BatchEligibility, BatchItem, BatchPlan } from "../../batch/plan.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { text } from "../../strings.ts";
import { fileIssue, referenceIssue } from "./model.ts";

const indexRecipes = {
  BAM: { op: "bam/index", creates: "BAM index (.bai)", coordinate: true },
  CRAM: { op: "bam/index", creates: "CRAM index (.crai)", coordinate: true },
  VCF: { op: "vcf/index", creates: "Variant index (.tbi or .csi)", coordinate: false },
  gVCF: { op: "vcf/index", creates: "Variant index (.tbi or .csi)", coordinate: false },
} as const;

export function indexRepair(file: GenomeFile): BatchEligibility {
  const facts = file.readiness;
  const recipe = indexRecipes[file.tag as keyof typeof indexRecipes];
  if (facts?.variant_problem) return { kind: "decision", reason: facts.variant_problem };
  if (facts?.index_blocker) return { kind: "decision", reason: facts.index_blocker };
  const hint = facts?.repairs?.find(
    ({ op, path }) => path === file.location && (op === recipe?.op || op === "vcf/bgzf")
  );
  if (facts?.quick_compress && file.location) {
    return {
      kind: "eligible",
      op: "vcf/bgzf",
      params: hint?.op === "vcf/bgzf" ? hint.params : { input: file.location, new_copy: true },
      creates: `${file.name}.gz and its index (.tbi or .csi) beside the original`,
    };
  }
  if (recipe?.coordinate && facts?.coordinate_sorted !== true)
    return { kind: "decision", reason: text.addIndexNeedsSort };
  if (facts?.index !== "missing" || !file.location || !recipe) {
    return { kind: "decision", reason: fileIssue(file) ?? text.needsFix };
  }
  return {
    kind: "eligible",
    op: recipe.op,
    params: hint?.op === recipe.op ? hint.params : { input: file.location },
    creates: `${recipe.creates} beside this file`,
  };
}

export function possibleSources(file: GenomeFile, person?: string) {
  const names = file.readiness?.possible_source_names;
  if (names?.length) return text.possibleVariantSources(names.join(", "), person);
}

export const repairKey = (file: GenomeFile) => `${file.id}:${file.generation ?? file.selection?.file_version ?? ""}`;

function repairItems(file: GenomeFile, failure?: string, person?: Person): BatchItem[] {
  const issue = fileIssue(file);
  if (!issue) return [];
  const item = {
    id: file.id,
    sourceKey: repairKey(file),
    label: file.name,
    person: person && { id: person.id, name: person.name },
  };
  const sources = possibleSources(file, person?.name);
  if (sources)
    return [
      {
        ...item,
        eligibility: { kind: "redundant", reason: `${file.readiness?.variant_problem ?? ""} ${sources}`.trim() },
      },
    ];
  const eligibility = failure ? ({ kind: "decision", reason: failure } as const) : indexRepair(file);
  const fixes: BatchItem[] = [{ ...item, eligibility }];
  if (eligibility.kind === "eligible" && referenceIssue(file) && file.ref) {
    fixes.push({
      ...item,
      id: `${file.id}:reference`,
      eligibility: { kind: "decision", reason: text.referenceNeeded(file.ref) },
    });
  }
  return fixes;
}

export function repairPlan(
  people: Person[],
  unassigned: GenomeFile[],
  failure: (file: GenomeFile) => string | undefined
): BatchPlan {
  const items = [
    ...people.flatMap((person) => person.files.flatMap((file) => repairItems(file, failure(file), person))),
    ...unassigned.flatMap((file) => repairItems(file, failure(file))),
  ];
  const makesCopy = items.some(({ eligibility }) => eligibility.kind === "eligible" && eligibility.op === "vcf/bgzf");
  return {
    title: makesCopy ? "Fix Library files" : "Make Library indexes",
    activity: makesCopy ? "Fixing" : "Indexing",
    explanation: makesCopy
      ? "New compressed copies and indexes stay beside your files. Your originals aren't changed or uploaded."
      : "The indexes stay beside your files. Your genome files aren't changed or uploaded.",
    items,
  };
}

export interface QuickFix {
  count: (person?: string) => number;
  open: (opener: HTMLElement, person?: string) => void;
  busy: boolean;
}
