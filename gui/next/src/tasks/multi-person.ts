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
const dfastaTags = new Set(["DFASTA", "DFNA"]);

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

  return selectedPeople.flatMap((person) => {
    const picked = bestFile(person, (file) => compatibleFile(file, "vcf/trio", "proband"), true);
    return picked ? [picked] : [];
  });
}

function pickDfastaCompareFiles(selectedPeople: readonly Person[]): GenomeFile[] | undefined {
  if (selectedPeople.length !== 2) return undefined;
  const picks = selectedPeople.map((person) => {
    const dfasta = bestFile(
      person,
      (file) => dfastaTags.has(file.tag.toUpperCase()) && compatibleFile(file, "raw/compare", "input"),
      false
    );
    if (dfasta) return { file: dfasta, isDfasta: true };
    const raw = bestFile(person, (file) => compatibleFile(file, "raw/compare", "input2"), false);
    return raw ? { file: raw, isDfasta: false } : undefined;
  });
  if (!picks[0] || !picks[1] || (!picks[0].isDfasta && !picks[1].isDfasta)) return undefined;
  return picks[0].isDfasta ? [picks[0].file, picks[1].file] : [picks[1].file, picks[0].file];
}

/** Multi-person tasks available for 2+ selected people in the Library, each linking to the shared task page. */
export function multiPersonActions(selectedPeople: readonly Person[]): MultiPersonAction[] {
  if (selectedPeople.length < 2) return [];
  const actions: MultiPersonAction[] = [];

  const relateFiles = selectedPeople.flatMap((person) => {
    const picked = bestFile(person, canRelate, true);
    return picked ? [picked] : [];
  });
  if (relateFiles.length >= 2) {
    actions.push({
      key: "relatives",
      label: taskById("relatives")?.name ?? message("next.tasks.relatives.name"),
      href: taskHref("relatives", { sources: relateFiles }),
    });
  }

  if (selectedPeople.length <= 3) {
    const trioFiles = pickTrioFiles(selectedPeople);
    if (trioFiles.length >= 2) {
      actions.push({
        key: "trio",
        label: taskById("trio")?.name ?? message("next.tasks.trio.name"),
        href: taskHref("trio", { sources: trioFiles }),
      });
    }
  }

  const dfastaCompareFiles = pickDfastaCompareFiles(selectedPeople);
  if (dfastaCompareFiles) {
    actions.push({
      key: "dfasta-compare",
      label: message("next.data.catalog.compare-dfasta"),
      href: taskHref("dfasta", { tool: "dfasta-compare", sources: dfastaCompareFiles }),
    });
  }

  if (selectedPeople.length <= 3) {
    const phaseFiles = selectedPeople.flatMap((person) => {
      const picked = bestFile(person, (file) => compatibleFile(file, "raw/phase", "input"), false);
      return picked ? [picked] : [];
    });
    if (phaseFiles.length >= 2) {
      actions.push({
        key: "dfasta-phase",
        label: message("next.data.catalog.trio-phase-dfasta"),
        href: taskHref("dfasta", { tool: "dfasta-phase", sources: phaseFiles }),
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

interface LinkedEntry {
  file: GenomeFile;
  path: string;
  person?: Person;
}

function resolveLinkedEntries(library: Library, linkedFiles: readonly string[]): LinkedEntry[] {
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
  const seen = new Set<string>();
  const resolved: LinkedEntry[] = [];
  for (const id of linkedFiles) {
    if (seen.has(id)) continue;
    const entry = byId.get(id);
    if (!entry) continue;
    seen.add(id);
    resolved.push(entry);
  }
  return resolved;
}

function assignTrioFields(
  op: "vcf/trio" | "raw/phase",
  childField: "proband" | "input",
  entries: readonly LinkedEntry[]
): Record<string, string> {
  const assigned: Record<string, string> = {};
  const used = new Set<string>();
  const targetNames = new Set<string>();

  const claim = (field: string, entry: LinkedEntry | undefined) => {
    if (!entry || assigned[field] || used.has(entry.file.id) || !compatibleFile(entry.file, op, field)) return false;
    assigned[field] = entry.path;
    used.add(entry.file.id);
    return true;
  };

  for (const entry of entries) {
    const rel = entry.person?.relationship?.trim() ?? "";
    const motherMatch = motherRole.exec(rel);
    if (motherMatch && claim("mother", entry)) {
      if (motherMatch[1]) targetNames.add(motherMatch[1].trim().toLowerCase());
      continue;
    }
    const fatherMatch = fatherRole.exec(rel);
    if (fatherMatch && claim("father", entry)) {
      if (fatherMatch[1]) targetNames.add(fatherMatch[1].trim().toLowerCase());
    }
  }

  if (targetNames.size) {
    const targetMatches = entries.filter(
      (entry) => !used.has(entry.file.id) && entry.person && targetNames.has(entry.person.name.trim().toLowerCase())
    );
    if (targetMatches.length === 1) claim(childField, targetMatches[0]);
  }
  if (!assigned[childField]) {
    const byRole = entries.find(
      (entry) => !used.has(entry.file.id) && childRole.test(entry.person?.relationship?.trim() ?? "")
    );
    claim(childField, byRole);
  }

  for (const field of [childField, "mother", "father"]) {
    if (assigned[field]) continue;
    const next = entries.find((entry) => !used.has(entry.file.id) && compatibleFile(entry.file, op, field));
    claim(field, next);
  }

  return assigned;
}

/** Prefills non-MultiSources multi-person tool fields from `?source=` query links. */
export function linkedFieldDrafts(
  op: string,
  library: Library,
  linkedFiles: readonly string[]
): Record<string, string> {
  const entries = resolveLinkedEntries(library, linkedFiles);
  if (!entries.length) return {};

  if (op === "vcf/trio") return assignTrioFields("vcf/trio", "proband", entries);
  if (op === "raw/phase") return assignTrioFields("raw/phase", "input", entries);

  if (op === "raw/compare") {
    const eligible = entries.filter(
      (entry) => compatibleFile(entry.file, op, "input") || compatibleFile(entry.file, op, "input2")
    );
    if (!eligible.length) return {};
    const ordered = [...eligible];
    if (
      ordered.length >= 2 &&
      !dfastaTags.has(ordered[0].file.tag.toUpperCase()) &&
      dfastaTags.has(ordered[1].file.tag.toUpperCase())
    ) {
      [ordered[0], ordered[1]] = [ordered[1], ordered[0]];
    }
    const assigned: Record<string, string> = {};
    if (ordered[0] && compatibleFile(ordered[0].file, op, "input")) assigned.input = ordered[0].path;
    if (ordered[1] && compatibleFile(ordered[1].file, op, "input2")) assigned.input2 = ordered[1].path;
    return assigned;
  }

  if (op === "microarray/compare") {
    const eligible = entries.filter((entry) => compatibleFile(entry.file, op, "input"));
    const assigned: Record<string, string> = {};
    if (eligible[0]) assigned.input = eligible[0].path;
    if (eligible[1] && compatibleFile(eligible[1].file, op, "input2")) assigned.input2 = eligible[1].path;
    return assigned;
  }

  return {};
}
