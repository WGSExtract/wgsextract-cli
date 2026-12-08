import type { BatchPlan } from "../batch/plan.ts";
import type { createBatchRun } from "../batch/run.svelte.ts";
import type { Job, JobsApi } from "../jobs/api.ts";
import type { GenomeFile, Library } from "../library.ts";
import type { OpenViewer } from "../routes/access/viewer.ts";
import { describe } from "../tools/api.ts";
import { catalog } from "../tools/catalog.ts";
import { compatibleFile, primaryInputs } from "../tools/context.ts";
import { taskGroupName, taskOnlyTools, type TaskDefinition, type TaskPart } from "./registry.ts";

/** A tool form a task page can show: a catalog tool or a task-only tool. */
export interface WrappedTool {
  slug: string;
  readonly label: string;
  ops: readonly string[];
}

export const wrappedTool = (slug: string): WrappedTool | undefined =>
  catalog.find((item) => item.slug === slug) ?? taskOnlyTools.find((item) => item.slug === slug);

/** The operations a task part offers: the whole tool, or the subset the part names. */
export const partOps = (part: TaskPart) => part.ops ?? wrappedTool(part.tool)?.ops ?? [];

/** Each part of a task with its tool, skipping any tool this build doesn't define. */
export const taskParts = (task: TaskDefinition) =>
  task.parts.flatMap((part) => {
    const tool = wrappedTool(part.tool);
    return tool ? [{ part, tool, ops: partOps(part) }] : [];
  });

/** Use declared main inputs: field names like vcf_input alone do not identify an operation's source. */
export async function partForFile(parts: ReturnType<typeof taskParts>, file: GenomeFile, signal: AbortSignal) {
  for (const part of parts) {
    if (signal.aborted) return;
    const descriptions = await Promise.allSettled(part.ops.map((op) => describe(op, signal)));
    const compatible = descriptions.some((result, index) => {
      if (result.status !== "fulfilled" || result.value.op !== part.ops[index]) return false;
      const { op, params } = result.value;
      return Boolean(params && primaryInputs(op, params).some(({ name }) => compatibleFile(file, op, name)));
    });
    if (compatible) return part;
  }
}

export const toolForOp = (op: string) => [...catalog, ...taskOnlyTools].find(({ ops }) => ops.includes(op));

/** What the Tasks page and search match: names, Classic aliases and the wrapped tools' names and operations. */
export const taskSearchText = (task: TaskDefinition) =>
  [
    task.name,
    task.about,
    taskGroupName(task.group),
    task.aliases ?? "",
    ...taskParts(task).flatMap(({ tool, ops }) => [
      tool.label,
      "keywords" in tool && typeof tool.keywords === "string" ? tool.keywords : "",
      ...ops,
    ]),
  ]
    .join(" ")
    .toLocaleLowerCase();

/** What a wrapped tool form needs from the app. */
export interface ToolContext {
  library?: Library;
  jobsApi: JobsApi;
  jobs?: ReadonlyMap<string, Job>;
  jobsReady?: boolean;
  onSubmitted?: (id: string) => void;
  openViewer?: OpenViewer;
  batch: ReturnType<typeof createBatchRun>;
  confirmBatch: (plan: BatchPlan, opener: HTMLElement) => void;
}
