import type { Person } from "../library.ts";
import { active, type Job } from "./api.ts";
import { jobPeople } from "./details.ts";

export type RailJob = { job: Job; person?: string };

const probes = new Set(["ref/status", "ref/library-list", "example-genome/list", "deps/list"]);

export function activeWork(jobs: Iterable<Job>, people: Person[]) {
  const visible = [...jobs].filter((job) => active(job) && !probes.has(job.op));
  const names = jobPeople(people);
  const running = visible.filter((job) => job.status === "running");
  const job = running.find(({ id }) => names.get(id)) ?? running.find(({ kind }) => kind !== "query") ?? running[0];
  return { count: visible.length, running: job ? { job, person: names.get(job.id) } : undefined };
}
