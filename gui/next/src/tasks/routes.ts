import { fileLinkSlug, jobLinkSlug, personLinkSlug, routeHref } from "../router.ts";
import { taskForTool, type TaskDefinition } from "./registry.ts";

type PersonRef = { id: string; name?: string } | string;
type FileRef = { id: string; name?: string } | string;

export interface TaskLinkOptions {
  person?: PersonRef | null;
  file?: FileRef | null;
  /** An unresolved person segment, kept verbatim. */
  personSegment?: string | null;
  /** An unresolved file segment, kept verbatim. */
  fileSegment?: string | null;
  tool?: string | null;
  op?: string | null;
  callers?: string | null;
  receipt?: string | null;
  repair?: string | null;
}

function entitySegments(head: string[], options?: TaskLinkOptions) {
  const segments = [...head];
  const personPart = options?.person
    ? encodeURIComponent(personLinkSlug(options.person))
    : options?.personSegment || undefined;
  const filePart = options?.file ? encodeURIComponent(fileLinkSlug(options.file)) : options?.fileSegment || undefined;
  if (personPart) {
    segments.push(personPart);
    if (filePart) segments.push(filePart);
  } else if (filePart) {
    segments.push("unassigned", filePart);
  }
  return segments.join("/");
}

/** `/next/task/<task>[/<person>[/<file>]]`, with the wrapped tool, operation or receipt in the query. */
export function taskHref(id: string, options?: TaskLinkOptions) {
  const query = new URLSearchParams();
  if (options?.tool) query.set("tool", options.tool);
  if (options?.op) query.set("op", options.op);
  if (options?.receipt) query.set("receipt", jobLinkSlug(options.receipt));
  if (options?.callers) query.set("callers", options.callers);
  if (options?.repair) query.set("repair", options.repair);
  return routeHref(entitySegments(["task", id], options), query);
}

/** The Tasks page, or the Tasks page for one person's files. */
export const tasksHref = (person?: PersonRef | null) =>
  routeHref(person ? `tasks/${encodeURIComponent(personLinkSlug(person))}` : "tasks");

export const geneHref = (options?: Pick<TaskLinkOptions, "person" | "file" | "personSegment" | "fileSegment">) =>
  routeHref(entitySegments(["gene"], options));

/**
 * The tool a task page shows when its link names none. A guided task leads
 * with its guided page, so its tools are always named.
 */
export const defaultTool = (task: TaskDefinition) => (task.page === "tools" ? task.parts[0].tool : undefined);

/** The task page that wraps a tool form, with that tool chosen. */
export function toolTaskHref(slug: string, options?: Omit<TaskLinkOptions, "tool">) {
  // The Gene page has its own route beside the viewer; its receipts stay on the task page.
  if (slug === "gene" && !options?.op && !options?.receipt) return geneHref(options);
  const match = taskForTool(slug, options?.op);
  if (!match) return tasksHref();
  const hasFile = options?.file || options?.fileSegment;
  return taskHref(match.task.id, { ...options, tool: !hasFile && defaultTool(match.task) === slug ? undefined : slug });
}
