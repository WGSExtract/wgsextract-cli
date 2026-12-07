import { bytes } from "../../jobs/format.ts";
import type { Library, Person } from "../../library.ts";
import type { BrowseEntry, Registration } from "../../library-edit.ts";
import { formatNumber } from "../../locale.ts";

export interface ScanProposalFile extends BrowseEntry {
  size_bytes: number;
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

export function proposalIdentity(proposal: ScanProposal): string {
  const fileKeys = proposal.files.map((file) => scanFileKey(file)).sort();
  if (fileKeys.length > 0) return `${proposal.kind}:${fileKeys.join("\0")}`;
  return `${proposal.kind}:${proposal.folder}:${proposal.sample_id ?? ""}:${proposal.key}`;
}

export function pendingProposalFiles(draft: ProposalDraft): ScanProposalFile[] {
  const imported = new Set(draft.importedKeys);
  return draft.proposal.files.filter(
    (file) =>
      !file.in_library &&
      !file.unlisted &&
      !file.online_only &&
      Boolean(file.file_version) &&
      !imported.has(scanFileKey(file))
  );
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
  const parts = ordered.map((kind) => `${formatNumber(counts.get(kind) ?? 0)} ${kind === "RAW" ? "MICROARRAY" : kind}`);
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
    // Same-name proposals of different kinds (a person's genome and kit) merge,
    // and so do names the user typed; identical default names of the same kind
    // (e.g. two "reads_R1" FASTQ folders) stay separate people.
    const targetEdited = trimmedName !== target.proposal.name.trim();
    for (const other of drafts) {
      const otherEdited = other.name.trim() !== other.proposal.name.trim();
      if (
        other !== target &&
        !other.personId &&
        other.name.trim() === trimmedName &&
        (targetEdited || otherEdited || other.proposal.kind !== target.proposal.kind)
      ) {
        other.personId = receipt.person_id;
      }
    }
  }
  if (pendingProposalFiles(target).length === 0) target.selected = false;
}

export function reconcileScanResult(result: ScanResult, library: Library): ScanResult {
  const personIds = new Set(library.people.map((person) => person.id));
  const assignedByKey = new Map<string, string>();
  const assignedByVersion = new Map<string, string>();
  const peopleByName = new Map<string, string[]>();
  for (const person of library.people) {
    const lower = person.name.toLowerCase();
    peopleByName.set(lower, [...(peopleByName.get(lower) ?? []), person.id]);
    for (const file of person.files) {
      if (file.selection) {
        assignedByKey.set(scanFileKey(file.selection), person.id);
        if (file.selection.file_version) assignedByVersion.set(file.selection.file_version, person.id);
      }
    }
  }
  const unlistedKeys = new Set<string>();
  const unlistedVersions = new Set<string>();
  for (const file of library.unlisted) {
    if (file.selection) {
      unlistedKeys.add(scanFileKey(file.selection));
      if (file.selection.file_version) unlistedVersions.add(file.selection.file_version);
    }
  }

  return {
    ...result,
    proposals: result.proposals.map((proposal) => {
      const ownerCounts = new Map<string, number>();
      const files = proposal.files.map((file): ScanProposalFile => {
        const key = scanFileKey(file);
        const owner =
          assignedByKey.get(key) ?? (file.file_version ? assignedByVersion.get(file.file_version) : undefined);
        if (owner) {
          ownerCounts.set(owner, (ownerCounts.get(owner) ?? 0) + 1);
          return { ...file, in_library: true, unlisted: undefined, existing_person_id: owner };
        }
        if (unlistedKeys.has(key) || (file.file_version !== undefined && unlistedVersions.has(file.file_version))) {
          return { ...file, in_library: false, unlisted: true, existing_person_id: undefined };
        }
        if (file.existing_person_id && !personIds.has(file.existing_person_id)) {
          return { ...file, in_library: false, existing_person_id: undefined };
        }
        if (file.existing_person_id && personIds.has(file.existing_person_id)) {
          ownerCounts.set(file.existing_person_id, (ownerCounts.get(file.existing_person_id) ?? 0) + 1);
        }
        return { ...file };
      });

      let existingPersonId: string | undefined;
      if (ownerCounts.size > 0) {
        let bestCount = -1;
        for (const [id, count] of ownerCounts) {
          if (count > bestCount) {
            bestCount = count;
            existingPersonId = id;
          }
        }
      } else if (proposal.existing_person_id && personIds.has(proposal.existing_person_id)) {
        existingPersonId = proposal.existing_person_id;
      } else {
        const matches = peopleByName.get(proposal.name.toLowerCase()) ?? [];
        if (matches.length === 1) existingPersonId = matches[0];
      }
      return { ...proposal, files, existing_person_id: existingPersonId };
    }),
  };
}

function matchPreviousDrafts(
  previous: readonly ProposalDraft[],
  nextProposals: readonly ScanProposal[]
): Map<number, ProposalDraft> {
  const prevFileSets = previous.map((draft) => new Set(draft.proposal.files.map((file) => scanFileKey(file))));
  const candidates: Array<{
    prevIndex: number;
    nextIndex: number;
    overlap: number;
    sameMeta: number;
    exactFiles: number;
  }> = [];

  for (let nextIndex = 0; nextIndex < nextProposals.length; nextIndex += 1) {
    const proposal = nextProposals[nextIndex];
    const nextKeys = proposal.files.map((file) => scanFileKey(file));
    for (let prevIndex = 0; prevIndex < previous.length; prevIndex += 1) {
      const prevKeys = prevFileSets[prevIndex];
      let overlap = 0;
      for (const key of nextKeys) {
        if (prevKeys.has(key)) overlap += 1;
      }
      if (overlap === 0) continue;
      const prevProposal = previous[prevIndex].proposal;
      const sameMeta = Number(prevProposal.kind === proposal.kind) + Number(prevProposal.folder === proposal.folder);
      const exactFiles = Number(overlap === prevKeys.size && overlap === nextKeys.length);
      candidates.push({ prevIndex, nextIndex, overlap, sameMeta, exactFiles });
    }
  }

  candidates.sort(
    (a, b) =>
      b.overlap - a.overlap ||
      b.sameMeta - a.sameMeta ||
      b.exactFiles - a.exactFiles ||
      a.prevIndex - b.prevIndex ||
      a.nextIndex - b.nextIndex
  );

  const matched = new Map<number, ProposalDraft>();
  const usedPrev = new Set<number>();
  for (const candidate of candidates) {
    if (matched.has(candidate.nextIndex) || usedPrev.has(candidate.prevIndex)) continue;
    matched.set(candidate.nextIndex, previous[candidate.prevIndex]);
    usedPrev.add(candidate.prevIndex);
  }
  return matched;
}

function mergeProposalDraft(
  proposal: ScanProposal,
  prev: ProposalDraft | undefined,
  personIds: ReadonlySet<string>,
  preserveStatus: boolean
): ProposalDraft {
  const fileKeys = new Set(proposal.files.map((file) => scanFileKey(file)));
  const matchedId =
    proposal.existing_person_id && personIds.has(proposal.existing_person_id) ? proposal.existing_person_id : "";
  const prevPersonId = prev?.personId && personIds.has(prev.personId) ? prev.personId : "";
  const userChangedPerson = prev !== undefined && prev.personId !== (prev.proposal.existing_person_id ?? "");
  // An explicit "New person" choice (empty id) must survive refreshes.
  const changedPersonId = prev?.personId === "" ? "" : prevPersonId || matchedId;
  const draft: ProposalDraft = {
    proposal,
    selected: false,
    dismissed: prev?.dismissed ?? false,
    personId: userChangedPerson ? changedPersonId : matchedId || prevPersonId,
    name: prev ? prev.name : proposal.name,
    importedKeys: prev ? prev.importedKeys.filter((key) => fileKeys.has(key)) : [],
  };
  if (preserveStatus && prev?.uncertain) draft.uncertain = true;
  if (preserveStatus && prev?.error) draft.error = prev.error;
  const hadPending = prev !== undefined && pendingProposalFiles(prev).length > 0;
  draft.selected =
    !draft.dismissed &&
    !draft.uncertain &&
    pendingProposalFiles(draft).length > 0 &&
    (hadPending && prev ? prev.selected : true);
  return draft;
}

export function mergeProposalDrafts(
  previous: readonly ProposalDraft[],
  nextResult: ScanResult,
  people: readonly Person[],
  options?: { preserveStatus?: boolean }
): ProposalDraft[] {
  const personIds = new Set(people.map((person) => person.id));
  const matchedPrevious = matchPreviousDrafts(previous, nextResult.proposals);
  const preserveStatus = Boolean(options?.preserveStatus);
  return nextResult.proposals.map((proposal, index) =>
    mergeProposalDraft(proposal, matchedPrevious.get(index), personIds, preserveStatus)
  );
}
