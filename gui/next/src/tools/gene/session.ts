import { geneFilters } from "../../../../app/shared/gene-page.js";
import { isRecord } from "../../json.ts";
import type { Filter, GeneDraft } from "./gene.ts";

type Session = { draft: GeneDraft; transcript: number; filter: Filter };
const key = (person: string | null) => `wgse-next-gene:${person ?? ""}`;

export function readGeneSession(person: string | null): Session | undefined {
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(key(person)) ?? "null");
    if (!isRecord(value) || !isRecord(value.draft)) return;
    const { gene, person: selected, alignment, vcf, depth } = value.draft;
    if (
      typeof gene !== "string" ||
      typeof selected !== "string" ||
      typeof alignment !== "string" ||
      typeof vcf !== "string"
    )
      return;
    return {
      draft: { gene, person: selected, alignment, vcf, depth: typeof depth === "number" ? depth : undefined },
      transcript: typeof value.transcript === "number" ? value.transcript : 0,
      filter: geneFilters.find((item) => value.filter === item) ?? "all",
    };
  } catch {
    /* Storage can be unavailable in a private webview. */
  }
}

export function saveGeneSession(person: string | null, session: Session) {
  try {
    sessionStorage.setItem(key(person), JSON.stringify(session));
  } catch {
    /* The displayed report does not depend on storage. */
  }
}
