import { toolIcon, type WgseIconName } from "../icons/wgse-icons.ts";
import type { GenomeFile, Person } from "../library.ts";
import { catalog, toolForOperation } from "../tools/catalog.ts";
import { readExtractSlug } from "../tools/recipes.ts";
import { message } from "../locale.ts";
import { text } from "../strings.ts";
import { toolTaskHref } from "../tasks/routes.ts";
import type { Job, Progress, ProgressUpdate } from "./api.ts";
import { datasetTaskLabels, opLabels } from "./op-labels.ts";

const taskNames: Record<string, () => string> = {
  "reads/align": () => text.alignJob,
  "reads/realign": () => text.realignJob,
  "microarray/make": () => text.makeDna,
  "reads/sort": () => message("next.jobs.task.sort"),
  "reads/index": () => message("next.jobs.task.index"),
  "vcf/compress": () => message("next.data.catalog.compress-vcf-with-bgzf"),
  "vcf/sort": () => message("next.data.catalog.sort-vcf"),
  "ref/get": () => message("next.jobs.task.downloadData"),
};
const toolFor = (op: string) => catalog.find(({ ops }) => ops.includes(op));

export function hasOperationLabel(op: string): boolean {
  return Object.hasOwn(taskNames, op) || Object.hasOwn(opLabels, op) || toolFor(op) !== undefined;
}

export function operationLabel(op: string, selector?: string): string {
  if (op === "qc/coverage") {
    return message(
      selector === "quick" ? "next.data.catalog.quick-coverage-estimate" : "next.data.catalog.detailed-coverage"
    );
  }
  if (op === "qc/multiqc" && selector === "metrics") {
    return message("next.jobs.task.multiqcMetrics");
  }
  if (op === "ref/index" && selector === "dense-sa") return message("next.jobs.task.refDenseSa");
  if (op === "ref/check" && selector === "count-ns") return message("next.data.file-catalog.reference-n-counts");
  if (selector && (op === "data/get" || op === "data/check" || op === "data/remove")) {
    if (selector === "vep") {
      return message(
        op === "data/get"
          ? "next.jobs.task.vepDownload"
          : op === "data/check"
            ? "next.jobs.task.vepVerify"
            : "next.jobs.task.vepDelete"
      );
    }
    const datasetLabel = Object.hasOwn(datasetTaskLabels, selector) ? datasetTaskLabels[selector] : undefined;
    if (datasetLabel) return message(datasetLabel);
  }
  const taskName = Object.hasOwn(taskNames, op) ? taskNames[op] : undefined;
  if (taskName) return taskName();
  const opLabel = Object.hasOwn(opLabels, op) ? opLabels[op] : undefined;
  if (opLabel) return message(opLabel);
  return toolFor(op)?.label ?? message("next.jobs.task.unknown");
}

export function jobIcon(op?: string): WgseIconName | undefined {
  if (!op) return undefined;
  const matched = toolFor(op);
  if (matched) return toolIcon(matched.slug);
  if (op.startsWith("vcf/")) return "vcf";
  if (op.startsWith("ancestry/")) return "ancestry";
  if (op.startsWith("lineage/y")) return "y-chromosome";
  if (op.startsWith("lineage/mt")) return "mtdna";
  return undefined;
}

export function jobTitle(
  job: Pick<Job, "op" | "reference_download" | "lane" | "destructive" | "recipe_selector">,
  person?: string
) {
  if (job.op === "reads/realign" && person) return message("next.jobs.task.realignPerson", { person });
  if (job.op === "microarray/make" && person) return message("next.jobs.task.dnaPerson", { person });
  if (job.reference_download) {
    const task = message("next.jobs.task.downloadReference", { code: job.reference_download.code });
    return person ? message("next.jobs.task.forPerson", { task, person }) : task;
  }
  if (job.op === "library/examples") {
    const task =
      job.recipe_selector === "test-genome-delete" || (job.destructive === true && job.lane !== "download")
        ? message("next.jobs.task.deleteTestGenome")
        : job.recipe_selector === "test-genome-install"
          ? message("next.jobs.task.refTestGenome")
          : job.recipe_selector === "test-genome-status"
            ? message("next.jobs.task.checkTestGenome")
            : job.recipe_selector === "download" || job.lane === "download"
              ? message("next.jobs.task.downloadExample")
              : operationLabel(job.op);
    return person ? message("next.jobs.task.forPerson", { task, person }) : task;
  }
  const task = operationLabel(job.op, job.recipe_selector);
  return person ? message("next.jobs.task.forPerson", { task, person }) : task;
}

export function jobOwners(people: readonly Person[], includeProvisional = true, inventory: readonly GenomeFile[] = []) {
  const files = new Map(people.flatMap((person) => person.files.map(({ id }) => [id, person] as const)));
  const owners = new Map<string, Person | undefined>();
  const outputs = new Map(inventory.map((file) => [file.id, file]));

  function rememberOwner(job: string, person: Person) {
    if (!owners.has(job)) owners.set(job, person);
    else if (owners.get(job)?.id !== person.id) owners.set(job, undefined);
  }

  for (const person of people) {
    for (const file of person.files) {
      outputs.set(file.id, file);
      if (includeProvisional && file.active_job) rememberOwner(file.active_job, person);
    }
  }
  for (const { id, job, status, source_ids, person_sources_complete } of outputs.values()) {
    if (!job || person_sources_complete === false) continue;
    const firstSource = source_ids?.[0];
    const source = firstSource
      ? person_sources_complete
        ? files.get(firstSource)
        : undefined
      : includeProvisional && status === "being_made"
        ? files.get(id)
        : undefined;
    if (!source || source_ids?.some((sourceId) => files.get(sourceId)?.id !== source.id)) continue;
    rememberOwner(job, source);
  }
  return owners;
}

export type Step = { name: string; status: NonNullable<Progress["step_status"]> };
export type ObservedStep = Step & { revision: number; sequence?: number };

export function rememberStep(
  steps: readonly ObservedStep[],
  progress: ProgressUpdate | undefined,
  revision: number
): readonly ObservedStep[] {
  if (!progress?.step || !progress.step_status) return steps;
  const index = steps.findIndex(({ name }) => name === progress.step);
  const previous = steps[index];
  if (previous && previous.revision >= revision) return steps;
  const sequence = previous?.sequence ?? progress.seq;
  const step = { name: progress.step, status: progress.step_status, revision, sequence };
  const next = index < 0 ? [...steps, step] : steps.map((entry, i) => (i === index ? step : entry));
  if (sequence === undefined || previous?.sequence !== undefined) return next.slice(-50);

  // Replay can give a snapshot-seeded step its first sequence number later.
  // Leave steps with no sequence in their observed slots.
  const sequenced = next
    .flatMap((entry) => (entry.sequence === undefined ? [] : [{ entry, sequence: entry.sequence }]))
    .sort((a, b) => a.sequence - b.sequence);
  let slot = 0;
  return next.map((entry) => (entry.sequence === undefined ? entry : (sequenced[slot++]?.entry ?? entry))).slice(-50);
}

export function numberReported(value?: number, minimum = 0): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= minimum;
}

export function stageLabel(stage: string) {
  if (stage === "Compress variants") return message("next.data.run.vcf-bgzf.action");
  if (stage === "Sort variants") return message("next.data.run.vcf-sort.action");
  if (stage === "Index variants") return message("next.data.run.vcf-index.action");
  if (stage === "tool") return message("next.jobs.working");
  if (!stage.startsWith("tool:")) return stage;
  const tool = stage.slice("tool:".length);
  return tool ? message("next.jobs.runningTool", { tool }) : message("next.jobs.working");
}

export function savedRecipeSlug({ op, recipe_selector: selector }: Job) {
  if (op === "reads/extract") return readExtractSlug(selector) ?? "region";
  if (op === "call/small" && selector && selector !== "indel") return selector;
  if (op === "vcf/repair") return selector === "ftdna" ? "repair-ftdna" : "vcf-prepare";
  if (op === "reads/merge") return selector === "fastq" ? "merge-fastq" : "merge-reads";
  if (op === "reads/align" && (selector === "dog" || selector === "cat")) return "pet-align";
  if (op === "qc/coverage") return selector === "quick" ? "coverage-sample" : "coverage";
  if (op === "ref/check" && selector === "count-ns") return "reference-n-counts";
  if (op === "ref/index" && selector === "dense-sa") return "sort-index";
}

export function savedRecipeSelector(job: Job) {
  if (job.op === "reads/align" && (job.recipe_selector === "dog" || job.recipe_selector === "cat")) {
    return job.recipe_selector;
  }
  if (job.op === "ref/index" && job.recipe_selector === "dense-sa") {
    return job.recipe_selector;
  }
  return savedRecipeSlug(job) ? undefined : job.recipe_selector;
}

export function toolHref(op: string, slug?: string, selector?: string) {
  if (op === "ref/check" && slug !== "reference-n-counts" && selector !== "count-ns") {
    return undefined;
  }
  const tool = toolForOperation(op, slug);
  return tool ? toolTaskHref(tool.slug, { op, selector }) : undefined;
}

export function recoveryLink(code?: string, repair?: string) {
  if (code === "setup_required") return { href: "/next/setup", label: message("next.settings.setupLink") };
  if (code === "path_not_allowed")
    return { href: "/next/settings", label: message("next.jobs.failure.allowedFolders") };
  if (code === "input_unavailable" || code === "fastq_input_missing" || code === "missing_input") {
    return { href: "/next/", label: message("next.jobs.failure.openLibrary") };
  }
  if (code === "reference_missing" || code === "reference_mismatch") {
    return { href: "/next/references/genomes", label: message("next.settings.reviewReferences") };
  }
  if (code === "vep_cache_missing") {
    return { href: "/next/references/data", label: message("next.settings.reviewReferences") };
  }
  if (code === "missing_dependency") return { href: "/next/programs", label: message("next.settings.reviewTools") };
  const href = repair && toolHref(repair);
  if (href && (code === "index_missing" || code === "index_stale" || code === "index_mismatch")) {
    return { href, label: message("next.jobs.failure.indexRepair") };
  }
}
