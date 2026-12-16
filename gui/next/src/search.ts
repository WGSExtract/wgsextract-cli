import type { GenomeFile, Person } from "./library.ts";
import { accessText } from "./routes/access/text.ts";
import { personHref } from "./routes/library/model.ts";
import { text } from "./strings.ts";
import { taskForTool, taskGroupName, tasks } from "./tasks/registry.ts";
import { taskHref, toolTaskHref } from "./tasks/routes.ts";
import { taskSearchText } from "./tasks/task-tools.ts";
import { catalog } from "./tools/catalog.ts";
import { compatibleFile } from "./tools/context.ts";

export interface SearchEntry {
  key: string;
  name: string;
  href: string;
  detail?: string;
  keywords?: string;
  person?: Pick<Person, "id" | "name" | "avatar">;
}

export function searchDestinations(people: readonly Person[], canAdd: boolean, canReportIssue = false): SearchEntry[] {
  const staticPages: ReadonlyArray<readonly [name: string, href: string, keywords?: string]> = [
    [text.library, "/next/", "my genomes"],
    [text.jobs, "/next/jobs"],
    [text.allTools, "/next/tasks", "tools tasks"],
    [accessText.viewer.title, "/next/viewer"],
    [text.referenceGenomes, "/next/references/genomes", "reference genomes"],
    [text.references, "/next/references/data", "reference data"],
    [text.programTools, "/next/programs", "tools programs optional dependencies install"],
    [text.learn, "/next/learn", "workflow guide"],
    ...(canReportIssue
      ? ([[text.reportIssue, "/next/settings#report-issue", "bug problem report issue"]] as const)
      : []),
    [text.settings, "/next/settings"],
    ...(canAdd ? [[text.add, "/next/add"] as const] : []),
  ];
  return [
    ...people.map((person) => ({
      key: `person:${person.id}`,
      name: person.name,
      detail: person.relationship,
      href: personHref(person),
      person,
    })),
    ...staticPages.map(([name, href, keywords]) => ({ key: href, name, href, keywords })),
  ];
}

function fileEntry(file: GenomeFile, person?: Person): SearchEntry {
  const inspect = catalog.find(({ slug }) => slug === "file-info")?.ops.some((op) => compatibleFile(file, op, "input"));
  return {
    key: `file:${file.id}`,
    name: file.name,
    detail: person?.name ?? text.unassigned,
    href: inspect ? toolTaskHref("file-info", { person, file }) : person ? personHref(person) : "/next/",
  };
}

export function searchEntries(
  query: string,
  people: readonly Person[],
  unassigned: readonly GenomeFile[],
  canAdd: boolean,
  canReportIssue = false
): SearchEntry[] {
  const destinations = searchDestinations(people, canAdd, canReportIssue);
  const term = query.trim().toLocaleLowerCase();
  if (!term) return destinations.slice(0, 30);
  const files = [
    ...people.flatMap((person) => person.files.map((file) => fileEntry(file, person))),
    ...unassigned.map((file) => fileEntry(file)),
  ];
  const taskEntries: SearchEntry[] = tasks.map((task) => ({
    key: `task:${task.id}`,
    name: task.name,
    detail: taskGroupName(task.group),
    keywords: taskSearchText(task),
    href: taskHref(task.id),
  }));
  // A tool that leads its task page, or shares its name, is already found through the task.
  const taskHrefs = new Set(taskEntries.map(({ href }) => href));
  const taskNames = new Set(taskEntries.map(({ name }) => name));
  const tools: SearchEntry[] = catalog
    .map(({ slug, label, keywords, ops }) => {
      const match = taskForTool(slug);
      return {
        key: `tool:${slug}`,
        name: label,
        detail: match?.task.name,
        keywords: [match ? taskGroupName(match.task.group) : "", keywords ?? "", ...ops].join(" "),
        href: toolTaskHref(slug),
      };
    })
    .filter(({ href, name }) => !taskHrefs.has(href) && !taskNames.has(name));
  return [...destinations, ...files, ...taskEntries, ...tools]
    .filter(
      (entry) =>
        entry.href && `${entry.name} ${entry.detail ?? ""} ${entry.keywords ?? ""}`.toLocaleLowerCase().includes(term)
    )
    .slice(0, 30);
}
