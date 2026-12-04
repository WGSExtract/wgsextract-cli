import type { Person } from "../library.ts";
import { dnaSourcePath } from "../guided/dna-test.ts";
import type { Job, JobOutput, SavedOutput } from "./api.ts";
import { jobOwners, jobTitle } from "./details.ts";

export function fileName(path: string) {
  return path.split(/[/\\]/).filter(Boolean).at(-1) ?? "";
}

export function listedFile(output: JobOutput): SavedOutput {
  return {
    name: fileName(output.path), kind: output.kind, role: output.role, size_bytes: output.size_bytes,
    label: output.label, format: output.metrics?.format,
  };
}

export function exportSource(job: Job) {
  const inputs = job.result?.inputs?.filter(({ role }) => role === "input") ?? [];
  return job.op === "microarray" && inputs.length === 1 ? inputs[0].path : undefined;
}

export function resultPerson(job: Job, people: readonly Person[]) {
  const owner = jobOwners(people).get(job.id);
  const source = exportSource(job);
  if (!source) return owner;
  // Only an exact recorded input in the current inventory is evidence of ownership.
  const matches = people.filter((person) => person.files.some((file) => dnaSourcePath(file) === source));
  if (matches.length !== 1 || (owner && owner.id !== matches[0].id)) return;
  return matches[0];
}

export function resultTitle(job: Job, person?: Person) {
  if (job.op !== "microarray") return jobTitle(job, person?.name);
  const subject = person ? `DNA-test files for ${person.name}` : "DNA-test files";
  return job.status === "succeeded" ? `${subject} are ready` : subject;
}

export function resultError(status?: number) {
  if (status === 404) return "This file or job receipt is no longer available. It may have been moved or deleted.";
  if (status === 409) return "This file or receipt changed. Refresh the result before trying again.";
  if (status === 403) return "This file can’t be revealed from its current location.";
  return "Couldn’t check or reveal the saved file. Try again on this computer.";
}
