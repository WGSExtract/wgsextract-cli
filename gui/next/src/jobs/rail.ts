import type { GenomeFile, Person } from "../library.ts";
import { active, groupJobs, userJobs, type Job } from "./api.ts";
import { jobSubjects, pathKey, type JobSubject } from "./subjects.ts";

export type RailJob = { job: Job; subject: JobSubject };

export function activeInputPaths(jobs: Iterable<Job>): Set<string> {
  const paths = new Set<string>();
  for (const job of userJobs(jobs)) {
    if (!active(job)) continue;
    for (const path of job.inputs?.paths ?? []) {
      if (path) paths.add(pathKey(path));
    }
  }
  return paths;
}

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
  const queued = activeJobs.filter(({ status }) => status === "queued");
  const running =
    live.find((job) => subjectFor(job).people.length) ?? live.find(({ kind }) => kind !== "query") ?? live[0];
  const activeByPerson = new Map<string, Job>();
  for (const job of [...live, ...queued]) {
    for (const owner of subjectFor(job).people) {
      if (!activeByPerson.has(owner.id)) activeByPerson.set(owner.id, job);
    }
  }
  const attentionByPerson = new Map<string, Job>();
  for (const job of attention) {
    for (const owner of subjectFor(job).people) {
      if (!attentionByPerson.has(owner.id)) attentionByPerson.set(owner.id, job);
    }
  }
  const byPerson = new Map<string, Job>(activeByPerson);
  for (const [id, job] of attentionByPerson) {
    if (!byPerson.has(id)) byPerson.set(id, job);
  }
  return {
    count: activeJobs.length,
    attention: attention.length,
    byPerson,
    activeByPerson,
    attentionByPerson,
    activePaths: activeInputPaths(activeJobs),
    running: running ? { job: running, subject: subjectFor(running) } : undefined,
  };
}

export type ActiveWork = ReturnType<typeof activeWork>;
