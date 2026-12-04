import type { Person } from "../library.ts";
import { active, userJobs, type Job } from "./api.ts";
import { jobPeople } from "./details.ts";

export type RailJob = { job: Job; person?: string };

export function activeWork(jobs: Iterable<Job>, people: Person[]) {
  const visible = userJobs(jobs).filter(active);
  const names = jobPeople(people);
  const running = visible.filter((job) => job.status === "running");
  const job = running.find(({ id }) => names.get(id)) ?? running.find(({ kind }) => kind !== "query") ?? running[0];
  return { count: visible.length, running: job ? { job, person: names.get(job.id) } : undefined };
}
