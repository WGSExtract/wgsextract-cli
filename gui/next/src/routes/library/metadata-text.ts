import { destructiveDisabledCode, isDeletableOrigin, labFileProtectedCode } from "../../../../app/shared/policy.ts";
import { LibraryError, type FileOrigin } from "../../library-edit.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { message, plural } from "../../locale.ts";
import { text } from "../../strings.ts";
import { isAlignment } from "./model.ts";

export interface LibraryManage {
  version: string;
  edited: (message: string, options?: { removed?: boolean }) => void | Promise<void>;
  reload: () => void;
}

export interface RemoveOutputsState {
  deleteOutputs: boolean;
  confirmedDelete: boolean;
  fileIds: string[];
  version?: string;
  loading: boolean;
}

const primaryKinds = new Set(["BAM", "CRAM", "VCF", "gVCF", "FASTQ"]);
const fastqExt = /\.(?:fastq|fq)(?:\.gz)?$/i;
const explicitMate = /(?<![^._-])(?:r|read)([12])(?![^._-])/gi;
const trailingMate = /(?<![^._-])([12])(?:[._-]\d{3})?$/;

export function fastqMate(name: string): 1 | 2 | undefined {
  const stem = name.replace(fastqExt, "");
  const explicit = [...stem.matchAll(explicitMate)];
  const raw = explicit.at(-1)?.[1] ?? trailingMate.exec(stem)?.[1];
  return raw === "1" ? 1 : raw === "2" ? 2 : undefined;
}

export function canBePrimary(file: GenomeFile): boolean {
  return file.status !== "being_made" && primaryKinds.has(file.tag);
}

export function primaryTargets(files: GenomeFile[]): GenomeFile[] {
  const [lead, mate] = files;
  if (!lead) return [];
  if (files.length === 2 && lead.tag === "FASTQ" && mate?.tag === "FASTQ") {
    return [lead, mate];
  }
  return [lead];
}

export function canSetPrimary(files: GenomeFile[]): boolean {
  const targets = primaryTargets(files);
  const [first] = targets;
  if (!first || !targets.every(canBePrimary)) return false;
  if (targets.length === 1 && first.tag === "FASTQ" && fastqMate(first.name) === 2) {
    return false;
  }
  return targets.some((item) => !item.primary);
}

export function preferredAlignment(sources: GenomeFile[], realigned: GenomeFile[]): GenomeFile | undefined {
  return (
    sources.find((file) => isAlignment(file) && file.primary) ?? (realigned.length === 1 ? realigned[0] : undefined)
  );
}

export function nextFileOrigin(origin?: FileOrigin): FileOrigin {
  return isDeletableOrigin(origin) ? "lab" : "generated";
}

export function personSummaryLine(person: Person, fileCountLabel: string, sourceTypes: string[]): string {
  return [
    person.relationship,
    person.first_tested ? metaText.firstTestedValue(person.first_tested) : undefined,
    fileCountLabel,
    ...sourceTypes,
  ]
    .filter(Boolean)
    .join(" · ");
}

export function removeOutputsErrorMessage(reason: unknown): { stale: boolean; message: string } {
  if (reason instanceof LibraryError) {
    if (reason.code === "library_changed") return { stale: true, message: text.libraryChanged };
    if (reason.code === labFileProtectedCode()) return { stale: false, message: metaText.deleteOutputsLabBlocked };
    if (reason.code === "path_not_allowed") return { stale: false, message: metaText.deleteOutputsPathBlocked };
    if (reason.code === destructiveDisabledCode()) return { stale: false, message: metaText.deleteOutputsNotAllowed };
  }
  return { stale: false, message: text.libraryEditFailed };
}

export const metaText = {
  get firstTested() {
    return message("next.libraryMeta.firstTested");
  },
  get firstTestedPlaceholder() {
    return message("next.libraryMeta.firstTestedPlaceholder");
  },
  firstTestedValue: (date: string) => message("next.libraryMeta.firstTestedValue", { date }),
  get primaryBadge() {
    return message("next.libraryMeta.primaryBadge");
  },
  get setPrimary() {
    return message("next.libraryMeta.setPrimary");
  },
  get primarySaved() {
    return message("next.libraryMeta.primarySaved");
  },
  get originLab() {
    return message("next.files.labOriginal");
  },
  get originGenerated() {
    return message("next.files.generated");
  },
  get markLab() {
    return message("next.files.markLabOriginal");
  },
  get markGenerated() {
    return message("next.files.markGenerated");
  },
  get originLabSaved() {
    return message("next.libraryMeta.originLabSaved");
  },
  get originGeneratedSaved() {
    return message("next.libraryMeta.originGeneratedSaved");
  },
  originSavedMany: (origin: FileOrigin, count: number) =>
    plural(
      origin === "lab"
        ? { one: "next.libraryMeta.originLabSavedMany.one", other: "next.libraryMeta.originLabSavedMany.other" }
        : {
            one: "next.libraryMeta.originGeneratedSavedMany.one",
            other: "next.libraryMeta.originGeneratedSavedMany.other",
          },
      count
    ),
  get selectAllFiles() {
    return message("next.libraryMeta.selectAllFiles");
  },
  selectFile: (name: string) => message("next.libraryMeta.selectFile", { name }),
  selectedCount: (count: number) =>
    plural({ one: "next.libraryMeta.selectedCount.one", other: "next.libraryMeta.selectedCount.other" }, count),
  get clearSelection() {
    return message("next.libraryMeta.clearSelection");
  },
  unlistSelected: (count: number) =>
    plural({ one: "next.libraryMeta.unlistSelected.one", other: "next.libraryMeta.unlistSelected.other" }, count),
  batchUnlistTitle: (count: number) =>
    plural({ one: "next.libraryMeta.batchUnlistTitle.one", other: "next.libraryMeta.batchUnlistTitle.other" }, count),
  get batchUnlistHelp() {
    return message("next.libraryMeta.batchUnlistHelp");
  },
  get batchUnlistConfirm() {
    return message("next.libraryMeta.batchUnlistConfirm");
  },
  batchUnlisted: (count: number) =>
    plural({ one: "next.libraryMeta.batchUnlisted.one", other: "next.libraryMeta.batchUnlisted.other" }, count),
  get loadingOutputs() {
    return message("next.libraryMeta.loadingOutputs");
  },
  get outputsLoadFailed() {
    return message("next.libraryMeta.outputsLoadFailed");
  },
  get noGeneratedOutputs() {
    return message("next.libraryMeta.noGeneratedOutputs");
  },
  deleteOutputsToggle: (count: number) =>
    plural(
      { one: "next.libraryMeta.deleteOutputsToggle.one", other: "next.libraryMeta.deleteOutputsToggle.other" },
      count
    ),
  get deleteOutputsDisabled() {
    return message("next.libraryMeta.deleteOutputsDisabled");
  },
  get deleteOutputsLabNote() {
    return message("next.libraryMeta.deleteOutputsLabNote");
  },
  get deleteOutputsListHeading() {
    return message("next.libraryMeta.deleteOutputsListHeading");
  },
  deleteOutputsIndexes: (indexes: string) => message("next.libraryMeta.deleteOutputsIndexes", { indexes }),
  deleteOutputsConfirmCheck: (count: number) =>
    plural(
      {
        one: "next.libraryMeta.deleteOutputsConfirmCheck.one",
        other: "next.libraryMeta.deleteOutputsConfirmCheck.other",
      },
      count
    ),
  get removeAndDeleteOutputs() {
    return message("next.libraryMeta.removeAndDeleteOutputs");
  },
  personRemovedWithOutputs: (count: number) =>
    plural(
      {
        one: "next.libraryMeta.personRemovedWithOutputs.one",
        other: "next.libraryMeta.personRemovedWithOutputs.other",
      },
      count
    ),
  get deleteOutputsLabBlocked() {
    return message("next.libraryMeta.deleteOutputsLabBlocked");
  },
  get deleteOutputsPathBlocked() {
    return message("next.libraryMeta.deleteOutputsPathBlocked");
  },
  get catalogUnreadable() {
    return message("next.libraryMeta.catalogUnreadable");
  },
  get deleteOutputsNotAllowed() {
    return message("next.libraryMeta.deleteOutputsNotAllowed");
  },
};
