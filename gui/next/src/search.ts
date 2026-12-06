import type { GenomeFile, Person } from "./library.ts";
import { accessText } from "./routes/access/text.ts";
import { personHref } from "./routes/library/model.ts";
import { settingsText } from "./settings/strings.ts";
import { text } from "./strings.ts";
import { catalog, toolGroup } from "./tools/catalog.ts";
import { compatibleFile } from "./tools/context.ts";

export interface SearchEntry {
  key: string;
  name: string;
  href: string;
  detail?: string;
  keywords?: string;
}

export function searchDestinations(people: readonly Person[], canAdd: boolean): SearchEntry[] {
  const staticPages: ReadonlyArray<readonly [name: string, href: string, keywords?: string]> = [
    [text.library, "#library", "my genomes"],
    [text.jobs, "#jobs"],
    [text.allTools, "#tools", "tools"],
    [text.references, "#references", "reference genomes reference data"],
    [settingsText.analysisTools, "#settings/tools", "tools optional dependencies install"],
    [accessText.viewer.title, "#viewer"],
    [text.learn, "#learn", "workflow guide"],
    [accessText.phone.title, "#phone"],
    [text.settings, "#settings"],
    ...(canAdd ? [[text.add, "#add"] as const] : []),
  ];
  return [
    ...people.map((person) => ({
      key: `person:${person.id}`,
      name: person.name,
      detail: person.relationship,
      href: personHref(person.id),
    })),
    ...staticPages.map(([name, href, keywords]) => ({ key: href, name, href, keywords })),
  ];
}

function fileEntry(file: GenomeFile, person?: Person): SearchEntry {
  const inspect = catalog.find(({ slug }) => slug === "file-info")?.ops.some((op) => compatibleFile(file, op, "input"));
  const query = new URLSearchParams({ file: file.id });
  if (person) query.set("person", person.id);
  return {
    key: `file:${file.id}`,
    name: file.name,
    detail: person?.name ?? text.unassigned,
    href: inspect ? `#tools/file-info?${query}` : person ? personHref(person.id) : "#library",
  };
}

export function searchEntries(
  query: string,
  people: readonly Person[],
  unassigned: readonly GenomeFile[],
  canAdd: boolean
): SearchEntry[] {
  const destinations = searchDestinations(people, canAdd);
  const term = query.trim().toLocaleLowerCase();
  if (!term) return destinations.slice(0, 30);
  const files = [
    ...people.flatMap((person) => person.files.map((file) => fileEntry(file, person))),
    ...unassigned.map((file) => fileEntry(file)),
  ];
  const tools: SearchEntry[] = catalog.map(({ slug, label, group, keywords, ops }) => ({
    key: `tool:${slug}`,
    name: label,
    detail: toolGroup(group),
    keywords: [group, keywords ?? "", ...ops].join(" "),
    href: `#tools/${slug}`,
  }));
  return [...destinations, ...files, ...tools]
    .filter(
      (entry) =>
        entry.href && `${entry.name} ${entry.detail ?? ""} ${entry.keywords ?? ""}`.toLocaleLowerCase().includes(term)
    )
    .slice(0, 30);
}
