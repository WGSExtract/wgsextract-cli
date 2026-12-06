import type { GenomeFile, Person } from "../library.ts";
import { message } from "../locale.ts";
import { text } from "../strings.ts";
import { derivedFiles } from "../routes/library/model.ts";
import type { Job, JobOutput, SavedOutput } from "./api.ts";
import { jobOwners, jobTitle } from "./details.ts";
import { fileName } from "./subjects.ts";

export { fileName };

export function listedFile(output: JobOutput): SavedOutput {
  return {
    name: fileName(output.path),
    kind: output.kind,
    role: output.role,
    size_bytes: output.size_bytes,
    label: output.label,
    format: output.metrics?.format,
  };
}

export function resultPerson(job: Job, people: readonly Person[], inventory: readonly GenomeFile[], sourceId?: string) {
  const owners = jobOwners(people, false);
  const owner = owners.get(job.id);
  if (job.op !== "microarray") return owner;
  // The host verified the input file, but only Library lineage can approve
  // attribution (a shared VCF might have supplied another person's sample).
  if (!sourceId) return;
  const outputs = inventory.filter((file) => file.job === job.id);
  const matches = people.filter(
    (person) => person.files.some((file) => file.id === sourceId) && derivedFiles(person, outputs).length > 0
  );
  if (matches.length !== 1 || (owners.has(job.id) && owner?.id !== matches[0].id)) return;
  return matches[0];
}

export function resultTitle(job: Job, person?: Person) {
  if (job.op !== "microarray") return jobTitle(job, person?.name);
  const subject = person ? message("next.jobs.task.dnaPerson", { person: person.name }) : text.dnaTest;
  return job.status === "succeeded" ? message("next.jobs.readySubject", { subject }) : subject;
}

export function resultError(status?: number) {
  if (status === 401) return message("next.files.phoneSessionExpired");
  if (status === 404) return message("next.jobs.fileNotFound");
  if (status === 409) return message("next.jobs.fileChanged");
  if (status === 403) return message("next.jobs.fileNotAllowed");
  return message("next.jobs.fileCheckFailed");
}
