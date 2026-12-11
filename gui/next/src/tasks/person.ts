import { ancestrySource } from "../guided/ancestry.ts";
import { acceptsConversionSource } from "../guided/convert.ts";
import { acceptsHirisPlex, hirisplexTask } from "../guided/hirisplex-s.ts";
import { localPath } from "../guided/operations.ts";
import type { GenomeFile, Person } from "../library.ts";
import { canMakeDfasta, canMakeDna, canMakeYfull, fileIssue, isAlignment } from "../routes/library/model.ts";
import { sourcePath } from "../tools/context.ts";
import { taskFits, tasks, type TaskDefinition } from "./registry.ts";
import { taskHref } from "./routes.ts";

/** File kinds determine what is listed; only ready, compatible files can be preselected. */
export function canStartTask(task: TaskDefinition, file: GenomeFile) {
  const path = sourcePath(file);
  if (
    !path ||
    !localPath(path) ||
    file.status !== "ready" ||
    file.compressed_copy_id ||
    fileIssue(file) ||
    !taskFits(task, [file.tag])
  )
    return false;
  if (task.id === "microarray") return canMakeDna(file);
  if (task.id === "dfasta") return canMakeDfasta(file);
  if (task.id === "yfull") return canMakeYfull(file);
  if (task.page === "ancestry") return Boolean(ancestrySource(path));
  if (task.page === "convert") return acceptsConversionSource(path);
  if (task.page === hirisplexTask) return acceptsHirisPlex(path);
  return true;
}

/** Prefer alignments for DNA tests, ancestry, conversion and HIrisPlex-S; other tasks need a single usable choice. */
export function personTaskHref(
  task: TaskDefinition,
  person: Person,
  files: readonly GenomeFile[],
  preferred?: GenomeFile
) {
  const fitting = files.filter((file) => canStartTask(task, file));
  const preferAlignment =
    task.page === "dna-test" || task.page === "ancestry" || task.page === "convert" || task.page === hirisplexTask;
  const alignments = preferAlignment ? fitting.filter(isAlignment) : [];
  const choices = alignments.length ? alignments : fitting;
  const preferredAlignment = preferred && alignments.find(({ id }) => id === preferred.id);
  const file = preferredAlignment ?? (choices.length === 1 ? choices[0] : undefined);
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
