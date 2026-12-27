import type { GenomeFile, Library, Person } from "../library.ts";
import { message } from "../locale.ts";
import { compatibleFile, sourcePath } from "../tools/context.ts";
import { taskById } from "./registry.ts";
import { taskHref } from "./routes.ts";

export interface MultiPersonAction {
  key: string;
  label: string;
  href: string;
}

const alignmentExt = /\.(?:bam|cram)$/i;
const gvcfExt = /(?:\.g\.vcf|\.gvcf)(?:\.(?:gz|bgz))?$|\.g\.bcf$/i;
const variantTags = new Set(["VCF", "GVCF", "BCF"]);
const alignmentTags = new Set(["BAM", "CRAM"]);
const cfastaTags = new Set(["CFASTA", "CFA"]);

const motherRole = /^(?:mother|mom|mum|maternal parent)(?:\s+of\s+(.+))?$/i;
const fatherRole = /^(?:father|dad|paternal parent)(?:\s+of\s+(.+))?$/i;
const childRole = /^(?:self|me|child|son|daughter|proband)$/i;

function fileRank(file: GenomeFile, preferAlignment: boolean): number {
  const path = sourcePath(file) ?? "";
  if (preferAlignment) {
    if (alignmentExt.test(path) && file.readiness?.index === "present") return 0;
    if (file.status === "ready") return alignmentExt.test(path) ? 2 : 1;
    return 3;
  }
  return file.status === "ready" ? 0 : 1;
}

function bestFile(
  person: Person,
  accept: (file: GenomeFile) => boolean,
  preferAlignment = true
): GenomeFile | undefined {
  return [...person.files]
    .filter(accept)
    .sort((a, b) => fileRank(a, preferAlignment) - fileRank(b, preferAlignment) || a.name.localeCompare(b.name))[0];
}

function canRelate(file: GenomeFile): boolean {
  const path = sourcePath(file);
  if (!path || !compatibleFile(file, "ancestry/relate", "inputs")) return false;
  if (file.tag.toUpperCase() === "GVCF" || gvcfExt.test(path)) return false;
  if (alignmentExt.test(path) && file.readiness?.index === "missing") return false;
  return true;
}

function pickTrioFiles(selectedPeople: readonly Person[]): GenomeFile[] {
  const variants = selectedPeople.flatMap((person) => {
    const picked = bestFile(
      person,
      (file) => variantTags.has(file.tag.toUpperCase()) && compatibleFile(file, "vcf/trio", "proband"),
      false
    );
    return picked ? [picked] : [];
  });
  if (variants.length === selectedPeople.length) return variants;

  const alignments = selectedPeople.flatMap((person) => {
    const picked = bestFile(
      person,
      (file) => alignmentTags.has(file.tag.toUpperCase()) && compatibleFile(file, "vcf/trio", "proband"),
      true
    );
    return picked ? [picked] : [];
  });
  if (alignments.length === selectedPeople.length) return alignments;

  return [];
}

function pickCfastaCompareFiles(selectedPeople: readonly Person[]): GenomeFile[] | undefined {
  if (selectedPeople.length !== 2) return undefined;
  const picks = selectedPeople.map((person) => {
    const cfasta = bestFile(
      person,
      (file) => cfastaTags.has(file.tag.toUpperCase()) && compatibleFile(file, "consensus/compare", "input"),
      false
    );
    if (cfasta) return { file: cfasta, isCfasta: true };
    const raw = bestFile(person, (file) => compatibleFile(file, "consensus/compare", "input2"), false);
    return raw ? { file: raw, isCfasta: false } : undefined;
  });
  if (!picks[0] || !picks[1] || (!picks[0].isCfasta && !picks[1].isCfasta)) return undefined;
  return picks[0].isCfasta ? [picks[0].file, picks[1].file] : [picks[1].file, picks[0].file];
}

/** Prefer two microarray files, which need no marker panel; otherwise each person's VCF. */
function pickSharedDnaFiles(people: readonly Person[]): GenomeFile[] | undefined {
  const accepts = (file: GenomeFile) => compatibleFile(file, "qc/segments", "input");
  const isVcf = (file: GenomeFile) => file.tag.toUpperCase() === "VCF";
  const pick = (person: Person, accept: (file: GenomeFile) => boolean) => {
    const file = bestFile(person, (candidate) => accepts(candidate) && accept(candidate), false);
    return file ? [file] : [];
  };
  if (people.length !== 2 || people[0]?.id === people[1]?.id) return;
  const microarrays = people.flatMap((person) => pick(person, (file) => !isVcf(file)));
  if (microarrays.length === 2) return microarrays;
  const files = people.flatMap((person) => {
    const vcf = pick(person, isVcf);
    return vcf.length ? vcf : pick(person, accepts);
  });
  return files.length === 2 ? files : undefined;
}

/** A shared DNA comparison of two Library people, when both have a file it reads. */
export function sharedDnaHref(people: readonly Person[]): string | undefined {
  const sources = pickSharedDnaFiles(people);
  return sources && taskHref("shared-dna", { sources });
}

/** Multi-person tasks available for 2+ selected people in the Library, each linking to the shared task page. */
export function multiPersonActions(selectedPeople: readonly Person[]): MultiPersonAction[] {
  if (selectedPeople.length < 2) return [];
  const actions: MultiPersonAction[] = [];

  const relateFiles = selectedPeople.flatMap((person) => {
    const picked = bestFile(person, canRelate, true);
    return picked ? [picked] : [];
  });
  if (relateFiles.length === selectedPeople.length) {
    actions.push({
      key: "relatives",
      label: taskById("relatives")?.name ?? message("next.tasks.relatives.name"),
      href: taskHref("relatives", { sources: relateFiles }),
    });
  }

  const sharedDna = sharedDnaHref(selectedPeople);
  if (sharedDna) actions.push({ key: "shared-dna", label: message("next.tasks.sharedDna.name"), href: sharedDna });

  if (selectedPeople.length <= 3) {
    const trioFiles = pickTrioFiles(selectedPeople);
    if (trioFiles.length === selectedPeople.length) {
      actions.push({
        key: "trio",
        label: taskById("trio")?.name ?? message("next.tasks.trio.name"),
        href: taskHref("trio", { sources: trioFiles }),
      });
    }
  }

  const cfastaCompareFiles = pickCfastaCompareFiles(selectedPeople);
  if (cfastaCompareFiles) {
    actions.push({
      key: "cfasta-compare",
      label: message("next.data.catalog.compare-cfasta"),
      href: taskHref("cfasta", { tool: "cfasta-compare", sources: cfastaCompareFiles }),
    });
  }

  if (selectedPeople.length <= 3) {
    const phaseFiles = selectedPeople.flatMap((person) => {
      const picked = bestFile(person, (file) => compatibleFile(file, "consensus/phase", "input"), false);
      return picked ? [picked] : [];
    });
    if (phaseFiles.length === selectedPeople.length) {
      actions.push({
        key: "cfasta-phase",
        label: message("next.data.catalog.trio-phase-cfasta"),
        href: taskHref("cfasta", { tool: "cfasta-phase", sources: phaseFiles }),
      });
    }
  }

  if (selectedPeople.length === 2) {
    const rawFiles = selectedPeople.flatMap((person) => {
      const picked = bestFile(person, (file) => compatibleFile(file, "microarray/compare", "input"), false);
      return picked ? [picked] : [];
    });
    if (rawFiles.length === 2) {
      actions.push({
        key: "compare-raw",
        label: message("next.data.file-catalog.compare-dna-test-files"),
        href: taskHref("raw-data", { tool: "compare-raw", sources: rawFiles }),
      });
    }
  }

  return actions;
}

export type LinkedReviewReason = "unavailable" | "roles";

export interface LinkedFieldResolution {
  drafts: Record<string, string>;
  needsReview: boolean;
  reviewReason?: LinkedReviewReason;
}

interface LinkedEntry {
  file: GenomeFile;
  path: string;
  person?: Person;
}

type ParsedRole =
  { kind: "mother"; target?: string } | { kind: "father"; target?: string } | { kind: "child" } | { kind: "none" };

interface AnnotatedEntry {
  entry: LinkedEntry;
  role: ParsedRole;
}

function libraryEntryMap(library: Library): Map<string, LinkedEntry> {
  const byId = new Map<string, LinkedEntry>();
  for (const person of library.people) {
    for (const file of person.files) {
      const path = sourcePath(file);
      if (path) byId.set(file.id, { file, path, person });
    }
  }
  for (const file of library.unassigned) {
    const path = sourcePath(file);
    if (path) byId.set(file.id, { file, path });
  }
  return byId;
}

function parseRelationship(person?: Person): ParsedRole {
  const rel = person?.relationship?.trim() ?? "";
  if (!rel) return { kind: "none" };
  const motherMatch = motherRole.exec(rel);
  if (motherMatch) return { kind: "mother", target: motherMatch[1]?.trim().toLowerCase() || undefined };
  const fatherMatch = fatherRole.exec(rel);
  if (fatherMatch) return { kind: "father", target: fatherMatch[1]?.trim().toLowerCase() || undefined };
  if (childRole.test(rel)) return { kind: "child" };
  return { kind: "none" };
}

function personNameKey(entry: LinkedEntry): string {
  return entry.person?.name.trim().toLowerCase() ?? "";
}

function assignTrioFields(
  op: "vcf/trio" | "consensus/phase",
  childField: "proband" | "input",
  linkedFiles: readonly string[],
  byId: ReadonlyMap<string, LinkedEntry>
): LinkedFieldResolution {
  const roleFields = [childField, "mother", "father"] as const;
  let hasMissing = linkedFiles.length > roleFields.length;
  const seen = new Set<string>();
  const slots: Array<LinkedEntry | undefined> = [];

  for (const id of linkedFiles.slice(0, roleFields.length)) {
    const entry = byId.get(id);
    if (!entry || seen.has(id) || !compatibleFile(entry.file, op, childField)) {
      slots.push(undefined);
      hasMissing = true;
      continue;
    }
    seen.add(id);
    slots.push(entry);
  }

  const annotated: AnnotatedEntry[] = slots.flatMap((entry) =>
    entry ? [{ entry, role: parseRelationship(entry.person) }] : []
  );
  if (!annotated.length) {
    return { drafts: {}, needsReview: hasMissing, reviewReason: hasMissing ? "unavailable" : undefined };
  }

  const drafts: Record<string, string> = {};
  const used = new Set<string>();
  const claim = (field: string, entry: LinkedEntry | undefined) => {
    if (!entry || drafts[field] || used.has(entry.file.id) || !compatibleFile(entry.file, op, field)) return false;
    drafts[field] = entry.path;
    used.add(entry.file.id);
    return true;
  };

  // Without relationship labels, only use positional click order when every linked source is intact.
  if (!annotated.some((item) => item.role.kind !== "none")) {
    if (hasMissing) return { drafts: {}, needsReview: true, reviewReason: "unavailable" };
    for (const [index, field] of roleFields.entries()) {
      const entry = slots[index];
      if (!entry) continue;
      if (!claim(field, entry)) return { drafts: {}, needsReview: true, reviewReason: "unavailable" };
    }
    return { drafts, needsReview: false, reviewReason: undefined };
  }

  let hasConflict = false;
  const mothers = annotated.filter((item) => item.role.kind === "mother");
  const fathers = annotated.filter((item) => item.role.kind === "father");
  const explicitChildren = annotated.filter((item) => item.role.kind === "child");
  const nonParents = annotated.filter((item) => item.role.kind === "child" || item.role.kind === "none");

  if (mothers.length > 1 || fathers.length > 1 || explicitChildren.length > 1) hasConflict = true;

  const soleMother = mothers.length === 1 ? mothers[0] : undefined;
  const soleFather = fathers.length === 1 ? fathers[0] : undefined;
  const soleExplicitChild = explicitChildren.length === 1 ? explicitChildren[0] : undefined;

  const targetOf = (item: AnnotatedEntry | undefined) =>
    item && (item.role.kind === "mother" || item.role.kind === "father") ? item.role.target : undefined;

  const motherTarget = targetOf(soleMother);
  const fatherTarget = targetOf(soleFather);

  const motherTargetMatches = motherTarget
    ? nonParents.filter((item) => personNameKey(item.entry) === motherTarget)
    : undefined;
  const fatherTargetMatches = fatherTarget
    ? nonParents.filter((item) => personNameKey(item.entry) === fatherTarget)
    : undefined;

  const motherTargetAmbiguous = Boolean(motherTargetMatches && motherTargetMatches.length > 1);
  const fatherTargetAmbiguous = Boolean(fatherTargetMatches && fatherTargetMatches.length > 1);
  if (motherTargetAmbiguous || fatherTargetAmbiguous) hasConflict = true;

  const motherTargetChild = motherTargetMatches?.length === 1 ? motherTargetMatches[0] : undefined;
  const fatherTargetChild = fatherTargetMatches?.length === 1 ? fatherTargetMatches[0] : undefined;

  const childCandidates: AnnotatedEntry[] = [];
  for (const candidate of [soleExplicitChild, motherTargetChild, fatherTargetChild]) {
    if (candidate && !childCandidates.includes(candidate)) childCandidates.push(candidate);
  }

  let resolvedChild: AnnotatedEntry | undefined;
  if (childCandidates.length > 1 || explicitChildren.length > 1) {
    hasConflict = true;
  } else if (childCandidates.length === 1) {
    resolvedChild = childCandidates[0];
  }

  if (resolvedChild) {
    const childName = personNameKey(resolvedChild.entry);
    claim(childField, resolvedChild.entry);

    if (soleMother) {
      if (motherTargetAmbiguous || (motherTarget && motherTarget !== childName)) hasConflict = true;
      else claim("mother", soleMother.entry);
    }
    if (soleFather) {
      if (fatherTargetAmbiguous || (fatherTarget && fatherTarget !== childName)) hasConflict = true;
      else claim("father", soleFather.entry);
    }
  } else {
    const explicitTargets = new Set([motherTarget, fatherTarget].filter((target): target is string => Boolean(target)));
    if (explicitTargets.size > 1) {
      hasConflict = true;
    } else if (explicitTargets.size === 1) {
      hasConflict = true;
      // Only assign targeted parents when no selected child candidate exists to contradict the named target.
      if (nonParents.length === 0) {
        if (soleMother && !motherTargetAmbiguous) claim("mother", soleMother.entry);
        if (soleFather && !fatherTargetAmbiguous) claim("father", soleFather.entry);
      } else {
        if (soleMother && !motherTarget) claim("mother", soleMother.entry);
        if (soleFather && !fatherTarget) claim("father", soleFather.entry);
      }
    } else {
      if (soleMother) claim("mother", soleMother.entry);
      if (soleFather) claim("father", soleFather.entry);
    }
  }

  if (!hasMissing && !hasConflict) {
    for (const field of roleFields) {
      if (drafts[field]) continue;
      const next = annotated.find(
        (item) =>
          item.role.kind === "none" && !used.has(item.entry.file.id) && compatibleFile(item.entry.file, op, field)
      );
      claim(field, next?.entry);
    }
  }

  const needsReview = hasMissing || hasConflict;
  return {
    drafts,
    needsReview,
    reviewReason: hasMissing ? "unavailable" : hasConflict ? "roles" : undefined,
  };
}

/** Prefills non-MultiSources multi-person tool fields from `?source=` query links. */
export function linkedFieldDrafts(op: string, library: Library, linkedFiles: readonly string[]): LinkedFieldResolution {
  if (!linkedFiles.length) return { drafts: {}, needsReview: false };
  const byId = libraryEntryMap(library);

  if (op === "vcf/trio") return assignTrioFields("vcf/trio", "proband", linkedFiles, byId);
  if (op === "consensus/phase") return assignTrioFields("consensus/phase", "input", linkedFiles, byId);

  if (op === "consensus/compare") {
    let hasMissing = linkedFiles.length > 2;
    const seen = new Set<string>();
    const slots: Array<LinkedEntry | undefined> = [];
    for (const id of linkedFiles.slice(0, 2)) {
      const entry = byId.get(id);
      if (
        !entry ||
        seen.has(id) ||
        !(compatibleFile(entry.file, op, "input") || compatibleFile(entry.file, op, "input2"))
      ) {
        slots.push(undefined);
        hasMissing = true;
        continue;
      }
      seen.add(id);
      slots.push(entry);
    }
    if (
      !hasMissing &&
      slots.length === 2 &&
      slots[0] &&
      slots[1] &&
      !cfastaTags.has(slots[0].file.tag.toUpperCase()) &&
      cfastaTags.has(slots[1].file.tag.toUpperCase())
    ) {
      [slots[0], slots[1]] = [slots[1], slots[0]];
    }
    const drafts: Record<string, string> = {};
    if (slots[0]) {
      if (compatibleFile(slots[0].file, op, "input")) drafts.input = slots[0].path;
      else hasMissing = true;
    }
    if (slots[1]) {
      if (compatibleFile(slots[1].file, op, "input2")) drafts.input2 = slots[1].path;
      else hasMissing = true;
    }
    return { drafts, needsReview: hasMissing, reviewReason: hasMissing ? "unavailable" : undefined };
  }

  if (op === "microarray/compare" || op === "qc/segments") {
    let hasMissing = linkedFiles.length > 2;
    const seen = new Set<string>();
    const fields = ["input", "input2"] as const;
    const drafts: Record<string, string> = {};
    for (const [index, id] of linkedFiles.slice(0, 2).entries()) {
      const entry = byId.get(id);
      const field = fields[index];
      if (!field || !entry || seen.has(id) || !compatibleFile(entry.file, op, field)) {
        hasMissing = true;
        continue;
      }
      seen.add(id);
      drafts[field] = entry.path;
    }
    return { drafts, needsReview: hasMissing, reviewReason: hasMissing ? "unavailable" : undefined };
  }

  return { drafts: {}, needsReview: false };
}
