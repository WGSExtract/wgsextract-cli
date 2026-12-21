import {
  exonNumbers,
  type GeneDocument,
  type GeneFilter,
  type GeneTranscript,
} from "../../../../app/shared/gene-page.ts";
import { desktopRequest } from "../../desktop-api.ts";
import { formatNumber } from "../../locale.ts";

export type GeneText = (key: string, values?: Record<string, string | number>) => string;
export type Filter = GeneFilter | "all";
export type GeneDraft = { gene: string; person: string; alignment: string; vcf: string; depth: number | undefined };
export type GeneInputs = { gene: string; alignment: string; vcf: string; minDepth?: number };
export type GeneResponse =
  | { document: GeneDocument; exportPath?: string; exportRows?: number }
  | { problem: string; message?: string; fileName?: string };

export async function geneRequest<T>(
  route: "manifest" | "gene/open" | "result/open" | "gene/iobio/open",
  body?: object,
  signal?: AbortSignal
) {
  const response = await desktopRequest(`/api/${route}`, {
    ...(body && { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) }),
    signal,
    // Lookups and exports run a request-bound CLI process with a 300 s daemon limit.
    timeoutMs: route === "gene/open" ? null : undefined,
  });
  return response.json() as Promise<T>;
}

export function geneText(strings: Record<string, string>): GeneText {
  return (key, values = {}) =>
    (strings[key] ?? key).replace(/%\{(\w+)\}/g, (match, name: string) => String(values[name] ?? match));
}

export function transcriptExons(document: GeneDocument, transcript: GeneTranscript) {
  const coverage = new Map(document.coverage.exons.map((exon) => [`${exon.start}-${exon.end}`, exon]));
  const numbers = exonNumbers(transcript);
  return transcript.exons.map(([start, end]) => {
    const key = `${start}-${end}`;
    return {
      key,
      start,
      end,
      number: numbers.get(key),
      stats: document.coverage.status === "ok" ? coverage.get(key) : undefined,
    };
  });
}

export const number = (value: number) => formatNumber(value, { maximumFractionDigits: 1 });
export const percent = (value: number) => formatNumber(value, { style: "percent", maximumFractionDigits: 1 });
export const display = (value: string | number | null | undefined) =>
  value == null || value === "" ? "—" : String(value);
