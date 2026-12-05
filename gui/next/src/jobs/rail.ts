import type { GenomeFile, Person } from "../library.ts";
import { active, groupJobs, userJobs, type Job } from "./api.ts";
import { jobSubjects, type JobSubject } from "./subjects.ts";

export type RailJob = { job: Job; subject: JobSubject };

export function activeWork(
  jobs: Iterable<Job>,
  people: Person[],
  inventory: GenomeFile[],
  dismissed?: ReadonlySet<string>
) {
  const visible = userJobs(jobs);
  const subjectFor = jobSubjects(people, inventory);
  const activeJobs = visible.filter(active);
  const { attention } = groupJobs(visible, dismissed);
  const live = activeJobs.filter(({ status }) => status === "running");
  const running =
    live.find((job) => subjectFor(job).people.length) ?? live.find(({ kind }) => kind !== "query") ?? live[0];
  const byPerson = new Map<string, Job>();
  for (const job of [...live, ...activeJobs.filter(({ status }) => status === "queued"), ...attention]) {
    for (const owner of subjectFor(job).people) {
      if (!byPerson.has(owner.id)) byPerson.set(owner.id, job);
    }
  }
  return {
    count: activeJobs.length,
    attention: attention.length,
    byPerson,
    running: running ? { job: running, subject: subjectFor(running) } : undefined,
  };
}
