import { message } from "../../locale.ts";
import {
  ViewerFileError,
  type LibraryViewerSession,
  type ViewerPresentation,
} from "../../../../app/shared/genome-viewer.js";
import type { ViewerBuild } from "../../../../app/shared/viewer-rows.js";
import { desktopRequest, readDesktopManifest } from "../../desktop-api.ts";
import type { GenomeFile } from "../../library.ts";
import { accessText } from "./text.ts";

type Selection =
  | { source: "library"; fileId: string }
  | { source: "result"; jobId: string; outputIndex: number }
  | { source: "job-input"; jobId: string };
export type ViewerEntry = (
  | Selection
  | { source: "manual"; presentation: ViewerPresentation }
  | { source: "remote"; presentation: LibraryViewerSession; destination: string }
) & {
  name: string;
  context?: string;
  file?: GenomeFile;
  locus?: string;
  build?: ViewerBuild;
  backLabel?: string;
  /** The online-only files the person approved after the viewer named them. */
  approvedOnlineOnly?: readonly string[];
};
export type OpenViewer = (entry: ViewerEntry, opener: HTMLElement) => boolean;
export type ViewerResult = ViewerPresentation | { problem: string; fileName?: string; onlineOnlyPaths?: string[] };
export type ViewerLabels = {
  locale: string;
  direction: string;
  strings: Record<string, string>;
};

export function viewerFormat(name: string) {
  // Match the host's supported formats without widening the preview's filesystem scope.
  return (
    /\.(bam|cram)$/i.exec(name)?.[1]?.toUpperCase() ?? (/\.(?:g\.?)?vcf\.(?:gz|bgz)$/i.test(name) ? "VCF" : undefined)
  );
}

export function libraryViewerEntry(file: GenomeFile, context?: string): ViewerEntry {
  return { source: "library", fileId: file.id, name: file.name, context, file };
}

/** The entry with more approved online-only files; the viewer reads no other online-only file. */
export function approveOnlineOnly(entry: ViewerEntry, files: readonly string[]): ViewerEntry {
  return { ...entry, approvedOnlineOnly: [...new Set([...(entry.approvedOnlineOnly ?? []), ...files])] };
}

/** The Library entry with its own online-only file approved, as the Library names it. */
export function approveOnlineOnlyTrack(entry: ViewerEntry): ViewerEntry {
  return approveOnlineOnly(entry, entry.file?.location ? [entry.file.location] : []);
}

export function viewerReturnLabel(entry: ViewerEntry, person?: string) {
  const t = accessText.viewer;
  if (entry.backLabel) return entry.backLabel;
  if (person) return t.backTo(person);
  return entry.source === "result" || entry.source === "job-input" ? t.backToResult : t.back;
}

export async function viewerPost<T>(
  action: "open-context" | "close" | "rsid" | "library-tracks" | "add-track",
  body: object,
  keepalive = false
) {
  const response = await desktopRequest(`/api/viewer/${action}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    keepalive,
    // Opening can scan the library and run a 30 s reference lookup. An rsid
    // cache miss can scan the full compressed marker table. Only close is cheap.
    timeoutMs: action === "close" ? undefined : null,
  });
  return response.json() as Promise<T>;
}

export function resolveViewer(entry: ViewerEntry) {
  if (entry.source === "manual" || entry.source === "remote") return Promise.resolve(entry.presentation);
  const selection: Selection =
    entry.source === "library"
      ? { source: "library", fileId: entry.fileId }
      : entry.source === "result"
        ? { source: "result", jobId: entry.jobId, outputIndex: entry.outputIndex }
        : { source: "job-input", jobId: entry.jobId };
  return viewerPost<ViewerResult>("open-context", {
    ...selection,
    locus: entry.locus,
    build: entry.build,
    ...(entry.approvedOnlineOnly?.length ? { approvedOnlineOnly: entry.approvedOnlineOnly } : {}),
  });
}

export function viewerFileProblem(error: unknown, strings: Record<string, string> | undefined) {
  const problem =
    error instanceof ViewerFileError ? strings?.[error.code]?.replaceAll("%{file}", error.fileName) : undefined;
  return problem ?? strings?.loadFailed ?? message("viewer.loadFailed");
}

export async function viewerLabels(signal?: AbortSignal) {
  const bundle = await readDesktopManifest<{
    localizationCode?: string;
    labels: { layoutDirection?: string; viewerStrings?: Record<string, string> };
  }>(signal);
  return {
    locale: bundle.localizationCode || "en",
    direction: bundle.labels.layoutDirection || "ltr",
    strings: bundle.labels.viewerStrings ?? {},
  } satisfies ViewerLabels;
}
