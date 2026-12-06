import { bytes } from "../../jobs/format.ts";
import type { Person } from "../../library.ts";
import type { BrowseEntry, Registration } from "../../library-edit.ts";
import { formatNumber } from "../../locale.ts";

export interface ScanProposalFile extends BrowseEntry {
  size_bytes: number;
  file_version: string;
  in_library: boolean;
  build?: string;
  vendor?: string;
  origin?: "lab" | "generated";
  unlisted?: boolean;
  existing_person_id?: string;
}

export interface ScanProposal {
  key: string;
  kind: "genome" | "microarray";
  name: string;
  folder: string;
  files: ScanProposalFile[];
  sample_id?: string;
  existing_person_id?: string;
  other_names?: string[];
}

export interface ScanResult {
  root: string;
  path: string;
  folder_name: string;
  proposals: ScanProposal[];
  file_count: number;
  truncated: boolean;
}

export interface ProposalDraft {
  proposal: ScanProposal;
  selected: boolean;
  dismissed: boolean;
  personId: string;
  name: string;
  importedKeys: string[];
  uncertain?: boolean;
  error?: string;
}

const kindOrder = ["CRAM", "BAM", "VCF", "gVCF", "FASTQ", "RAW"] as const;

export function scanFileKey(file: Pick<BrowseEntry, "root" | "path">): string {
  return `${file.root}/${file.path}`;
}

export function pendingProposalFiles(draft: ProposalDraft): ScanProposalFile[] {
  const imported = new Set(draft.importedKeys);
  return draft.proposal.files.filter((file) => !file.in_library && !file.unlisted && !imported.has(scanFileKey(file)));
}

export function buildProposalDrafts(result: ScanResult, people: readonly Person[]): ProposalDraft[] {
  const personIds = new Set(people.map((person) => person.id));
  return result.proposals.map((proposal) => {
    const matchedId =
      proposal.existing_person_id && personIds.has(proposal.existing_person_id) ? proposal.existing_person_id : "";
    const draft: ProposalDraft = {
      proposal,
      selected: false,
      dismissed: false,
      personId: matchedId,
      name: proposal.name,
      importedKeys: [],
    };
    draft.selected = pendingProposalFiles(draft).length > 0;
    return draft;
  });
}

export function activeDrafts(drafts: readonly ProposalDraft[]): ProposalDraft[] {
  return drafts.filter((draft) => !draft.dismissed);
}

export function dismissedDrafts(drafts: readonly ProposalDraft[]): ProposalDraft[] {
  return drafts.filter((draft) => draft.dismissed);
}

export function actionableDrafts(drafts: readonly ProposalDraft[]): ProposalDraft[] {
  return drafts.filter((draft) => !draft.dismissed && !draft.uncertain && pendingProposalFiles(draft).length > 0);
}

export function selectedActionableDrafts(drafts: readonly ProposalDraft[]): ProposalDraft[] {
  return actionableDrafts(drafts).filter((draft) => draft.selected);
}

export function isDraftReady(draft: ProposalDraft, people: readonly Person[]): boolean {
  if (draft.personId) return people.some((person) => person.id === draft.personId);
  return draft.name.trim().length > 0;
}

export function proposalFileSummary(files: readonly ScanProposalFile[]): string {
  const counts = new Map<string, number>();
  let totalBytes = 0;
  for (const file of files) {
    counts.set(file.kind, (counts.get(file.kind) ?? 0) + 1);
    totalBytes += file.size_bytes;
  }
  const ordered = [
    ...kindOrder.filter((kind) => counts.has(kind)),
    ...[...counts.keys()].filter((kind) => !(kindOrder as readonly string[]).includes(kind)).sort(),
  ];
  const parts = ordered.map((kind) => `${formatNumber(counts.get(kind) ?? 0)} ${kind === "RAW" ? "KIT" : kind}`);
  if (totalBytes > 0) parts.push(bytes(totalBytes));
  return parts.join(" · ");
}

export function applyImportReceipt(
  drafts: ProposalDraft[],
  target: ProposalDraft,
  file: ScanProposalFile,
  receipt: Registration
): void {
  const key = scanFileKey(file);
  if (!target.importedKeys.includes(key)) target.importedKeys = [...target.importedKeys, key];
  const createdNew = !target.personId;
  const trimmedName = target.name.trim();
  target.personId = receipt.person_id;
  if (createdNew && trimmedName) {
    for (const other of drafts) {
      if (other !== target && !other.personId && other.name.trim() === trimmedName) {
        other.personId = receipt.person_id;
      }
    }
  }
  if (pendingProposalFiles(target).length === 0) target.selected = false;
}
