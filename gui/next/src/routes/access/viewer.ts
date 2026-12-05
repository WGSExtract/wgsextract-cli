import type { LibraryViewerSession } from "../../../../app/shared/genome-viewer.js";
import { desktopFetch } from "../../desktop-api.ts";
import type { GenomeFile } from "../../library.ts";

type Selection = { source: "library"; fileId: string } | { source: "result"; jobId: string; outputIndex: number };
export type ViewerEntry = Selection & { name: string; context?: string; file?: GenomeFile };
export type OpenViewer = (entry: ViewerEntry, opener: HTMLElement) => void;
export type ViewerResult = LibraryViewerSession | { problem: string };
export type ViewerLabels = {
  locale: string;
  direction: string;
  strings: Record<string, string>;
};

export function viewerFormat(name: string) {
  // Match the host's supported formats without widening the preview's filesystem scope.
  return (
    /\.(bam|cram)$/i.exec(name)?.[1].toUpperCase() ?? (/\.(?:g\.?)?vcf\.(?:gz|bgz)$/i.test(name) ? "VCF" : undefined)
  );
}

export function libraryViewerEntry(file: GenomeFile, context?: string): ViewerEntry {
  return { source: "library", fileId: file.id, name: file.name, context, file };
}

export async function viewerPost<T>(action: "open-context" | "close" | "rsid", body: object, keepalive = false) {
  const response = await desktopFetch(`/api/viewer/${action}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    keepalive,
  });
  if (!response.ok) throw new Error("Viewer request failed");
  return response.json() as Promise<T>;
}

export function resolveViewer(entry: ViewerEntry) {
  const selection: Selection =
    entry.source === "library"
      ? { source: "library", fileId: entry.fileId }
      : { source: "result", jobId: entry.jobId, outputIndex: entry.outputIndex };
  return viewerPost<ViewerResult>("open-context", selection);
}

export async function viewerLabels() {
  const response = await desktopFetch("/api/manifest");
  if (!response.ok) throw new Error("Viewer labels unavailable");
  const bundle = (await response.json()) as {
    localizationCode?: string;
    labels: { layoutDirection?: string; viewerStrings?: Record<string, string> };
  };
  return {
    locale: bundle.localizationCode || "en",
    direction: bundle.labels.layoutDirection || "ltr",
    strings: bundle.labels.viewerStrings ?? {},
  } satisfies ViewerLabels;
}
