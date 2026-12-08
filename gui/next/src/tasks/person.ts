import type { GenomeFile, Person } from "../library.ts";
import { fileIssue, isAlignment } from "../routes/library/model.ts";
import { taskFits, tasks, type TaskDefinition } from "./registry.ts";
import { taskHref } from "./routes.ts";

/** A person's files that tasks can start from now. */
export const taskFiles = (person: Person) =>
  person.files.filter((file) => file.status === "ready" && !file.compressed_copy_id && !fileIssue(file));

export const fittingFiles = (task: TaskDefinition, files: readonly GenomeFile[]) =>
  files.filter((file) => taskFits(task, [file.tag]));

/**
 * The task page for this person, with the file chosen when the choice is clear: the preferred
 * alignment, the only alignment, or the only file that fits. Reads still need aligning, so
 * aligning chooses them over an existing alignment.
 */
export function personTaskHref(
  task: TaskDefinition,
  person: Person,
  files: readonly GenomeFile[],
  preferred?: GenomeFile
) {
  const fitting = fittingFiles(task, files);
  const reads = fitting.filter(({ tag }) => tag === "FASTQ");
  const alignments = fitting.filter(isAlignment);
  const lead = task.id === "align" && reads.length ? reads : alignments.length ? alignments : fitting;
  const file = preferred && fitting.includes(preferred) ? preferred : lead.length === 1 ? lead[0] : undefined;
  return taskHref(task.id, { person, file });
}

/** The most used tasks that fit these files, for the person page's short list. */
export function topTasks(
  files: readonly GenomeFile[],
  options: { health: boolean; limit?: number; ready?: (task: TaskDefinition) => boolean }
) {
  const tags = files.map(({ tag }) => tag);
  return tasks
    .filter(
      (task) =>
        task.top !== undefined &&
        (options.health || !task.health) &&
        taskFits(task, tags) &&
        (options.ready?.(task) ?? true)
    )
    .sort((left, right) => (left.top ?? 0) - (right.top ?? 0))
    .slice(0, options.limit ?? 6);
}
