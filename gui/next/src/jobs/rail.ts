import type { GenomeFile, Person } from "../library.ts";
import { active, groupJobs, userJobs, type Job } from "./api.ts";
import { jobOwners } from "./details.ts";

export type RailJob = { job: Job; person?: string };

export function activeWork(jobs: Iterable<Job>, people: Person[], inventory: GenomeFile[]) {
  const visible = userJobs(jobs);
  const owners = jobOwners(people, true, inventory);
  const activeJobs = visible.filter(active);
  const { attention } = groupJobs(visible);
  const live = activeJobs.filter(({ status }) => status === "running");
  const running = live.find(({ id }) => owners.get(id)) ?? live.find(({ kind }) => kind !== "query") ?? live[0];
  const byPerson = new Map<string, Job>();
  for (const job of [...live, ...activeJobs.filter(({ status }) => status === "queued"), ...attention]) {
    const owner = owners.get(job.id);
    if (owner && !byPerson.has(owner.id)) byPerson.set(owner.id, job);
  }
  return {
    count: activeJobs.length,
    attention: attention.length,
    byPerson,
    running: running ? { job: running, person: owners.get(running.id)?.name } : undefined,
  };
}
