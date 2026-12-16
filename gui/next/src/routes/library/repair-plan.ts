import type { BatchEligibility, BatchItem, BatchPlan } from "../../batch/plan.ts";
import { localPath } from "../../guided/operations.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { message } from "../../locale.ts";
import type { RepairHint } from "../../repair.ts";
import { text } from "../../strings.ts";
import { fileIssue, isVariant } from "./model.ts";

const indexRecipes = {
  BAM: { op: "reads/index", creates: "next.library.repair.bam", coordinate: true },
  CRAM: { op: "reads/index", creates: "next.library.repair.cram", coordinate: true },
  VCF: { op: "vcf/index", creates: "next.library.repair.variant", coordinate: false },
  gVCF: { op: "vcf/index", creates: "next.library.repair.variant", coordinate: false },
  BCF: { op: "vcf/index", creates: "next.library.repair.variant", coordinate: false },
} as const;

function sortedCopyName(name: string) {
  if (/\.g\.vcf(?:\.(?:gz|bgz))?$/i.test(name)) return name.replace(/\.g\.vcf(?:\.(?:gz|bgz))?$/i, "_sorted.g.vcf.gz");
  if (/\.gvcf(?:\.(?:gz|bgz))?$/i.test(name)) return name.replace(/\.gvcf(?:\.(?:gz|bgz))?$/i, "_sorted.gvcf.gz");
  if (/\.(?:vcf(?:\.(?:gz|bgz))?|bcf)$/i.test(name)) {
    return name.replace(/\.(?:vcf(?:\.(?:gz|bgz))?|bcf)$/i, "_sorted.vcf.gz");
  }
  return `${name}_sorted.vcf.gz`;
}

export function indexRepair(file: GenomeFile): BatchEligibility {
  const facts = file.readiness;
  const recipe = indexRecipes[file.tag as keyof typeof indexRecipes];
  if (facts?.variant_problem) return { kind: "decision", reason: facts.variant_problem };
  if (facts?.index_blocker) return { kind: "decision", reason: facts.index_blocker };
  const hint = facts?.repairs?.find(
    ({ op, path }) => path === file.location && (op === recipe?.op || op === "vcf/compress" || op === "vcf/sort")
  );
  if (facts?.quick_sort && file.location) {
    return {
      kind: "eligible",
      op: "vcf/sort",
      params: hint?.op === "vcf/sort" ? hint.params : { input: file.location, new_copy: true },
      creates: message("next.library.repair.sortVcf", { name: sortedCopyName(file.name) }),
    };
  }
  if (facts?.quick_compress && file.location) {
    return {
      kind: "eligible",
      op: "vcf/compress",
      params: hint?.op === "vcf/compress" ? hint.params : { input: file.location, new_copy: true },
      creates: message("next.library.repair.bgzf", { name: file.name.replace(/\.vcf\.(?:gz|bgz)$/i, "_bgzf.vcf") }),
    };
  }
  if (recipe?.coordinate && facts?.coordinate_sorted !== true)
    return { kind: "decision", reason: text.addIndexNeedsSort };
  if ((facts?.index !== "missing" && facts?.index !== "stale") || !file.location || !recipe) {
    return { kind: "decision", reason: fileIssue(file) ?? text.needsFix };
  }
  return {
    kind: "eligible",
    op: recipe.op,
    params: hint?.op === recipe.op ? hint.params : { input: file.location },
    creates: message("next.library.repair.newIndex", { index: message(recipe.creates) }),
  };
}

export function verifyIndexRepair(file: GenomeFile): RepairHint | undefined {
  const facts = file.readiness;
  const recipe = indexRecipes[file.tag as keyof typeof indexRecipes];
  if (
    facts?.index !== "stale" ||
    !file.location ||
    !recipe ||
    facts.variant_problem ||
    facts.index_blocker ||
    facts.quick_compress ||
    facts.quick_sort ||
    facts.repairs?.some(({ op }) => op === "reads/sort") ||
    (recipe.coordinate && facts.coordinate_sorted !== true)
  ) {
    return undefined;
  }
  return { op: recipe.op, path: file.location, params: { input: file.location, verify: true } };
}

export function staleIndexRebuildRepair(file: GenomeFile): RepairHint | undefined {
  const verify = verifyIndexRepair(file);
  if (!verify) return undefined;
  const hint = file.readiness?.repairs?.find(({ op, path }) => path === verify.path && op === verify.op);
  return { op: verify.op, path: verify.path, params: hint ? hint.params : { input: verify.path } };
}

export interface ReviewFixEntry {
  file: GenomeFile;
  syntheticMissing?: boolean;
}

export function resolveLiveFixes(
  entries: readonly ReviewFixEntry[] | undefined,
  files: readonly GenomeFile[]
): GenomeFile[] | undefined {
  if (!entries) return undefined;
  return entries.map(({ file, syntheticMissing }) => {
    const current = files.find((candidate) => candidate.id === file.id);
    if (!current) return file;
    if (syntheticMissing && current.readiness?.index !== "missing" && current.generation === file.generation) {
      return file;
    }
    return current;
  });
}

export function showReviewAddIndex(file: GenomeFile): boolean {
  const readiness = file.readiness;
  return Boolean(
    (readiness?.index === "missing" ||
      readiness?.index === "stale" ||
      readiness?.quick_compress ||
      readiness?.quick_sort) &&
    !readiness.variant_problem &&
    !readiness.index_blocker &&
    !readiness.repairs?.some(({ op }) => op === "reads/sort")
  );
}

const COMPRESSED_COPY_CONFLICT_BLOCKERS = new Set([
  "A compressed file with this name already exists. It won't be replaced.",
  "An existing index uses the compressed copy's name. It won't be replaced.",
]);

function isCompressedCopyConflict(blocker: string): boolean {
  return COMPRESSED_COPY_CONFLICT_BLOCKERS.has(blocker.trim());
}

/**
 * Executable repairs shown inline inside Library Review fix.
 * When a variant file hits a compressed-copy conflict blocker (an existing `.vcf.gz`
 * sibling or companion index that must not be replaced), offer an inline `vcf/sort`
 * (`new_copy: true`) repair so the user can queue non-overwriting sorted copies
 * without leaving the dialog. Other blockers (such as an existing sorted copy or an
 * unwritable folder) keep the tool-form fallback unless the server provides a repair hint.
 */
export function fixReviewRepairs(file: GenomeFile): RepairHint[] {
  const readiness = file.readiness;
  if (!readiness || readiness.variant_problem) return [];
  const handledByAddIndex = showReviewAddIndex(file);
  const direct =
    readiness.repairs?.filter(
      ({ op, params }) =>
        op === "reads/sort" ||
        op === "ref/index" ||
        ((op === "vcf/compress" || op === "vcf/sort") && (!handledByAddIndex || !params.new_copy))
    ) ?? [];
  if (direct.length > 0 || handledByAddIndex || !readiness.index_blocker) return direct;
  const path = file.location;
  if (!path || !localPath(path)) return [];
  if (isVariant(file) && isCompressedCopyConflict(readiness.index_blocker)) {
    return [{ op: "vcf/sort", path, params: { input: path, new_copy: true } }];
  }
  return [];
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
    person: person && { id: person.id, name: person.name, ...(person.avatar ? { avatar: person.avatar } : {}) },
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
  return [{ ...item, eligibility }];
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
  const makesCopy = items.some(
    ({ eligibility }) =>
      eligibility.kind === "eligible" && (eligibility.op === "vcf/compress" || eligibility.op === "vcf/sort")
  );
  return {
    title: makesCopy ? message("next.library.repair.fix") : message("next.library.repair.index"),
    activity: makesCopy ? message("next.library.repair.fixing") : message("next.library.repair.indexing"),
    explanation: makesCopy
      ? message("next.library.repair.copyDisclosure")
      : message("next.library.repair.indexDisclosure"),
    items,
  };
}

export interface QuickFix {
  count: (person?: string) => number;
  open: (opener: HTMLElement, person?: string) => void;
  busy: boolean;
}
