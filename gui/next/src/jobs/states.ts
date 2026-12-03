import { type Job, type JobStatus } from "./api.ts";

export function stateTime(job: Job) {
  return job.finished ?? job.started ?? job.created;
}

export function summarizeStates(jobs: Iterable<Job>) {
  const states = new Map<JobStatus, { count: number; latest: Job; tied: number }>();
  for (const job of jobs) {
    const previous = states.get(job.status);
    const count = (previous?.count ?? 0) + 1;
    if (!previous || stateTime(job) > stateTime(previous.latest)) {
      states.set(job.status, { count, latest: job, tied: 1 });
    } else {
      const tied = previous.tied + Number(stateTime(job) === stateTime(previous.latest));
      states.set(job.status, { ...previous, count, tied });
    }
  }
  return states;
}

export function resultCounts(job: Job) {
  const outputs = job.output_count ?? (job.result && (job.result.outputs?.length ?? 0));
  const warnings = job.warning_count ?? (job.result && (job.result.warnings?.length ?? 0));
  return outputs === undefined || warnings === undefined ? undefined : { outputs, warnings };
}

export const statesText = {
  title: "Empty, loading and error states",
  link: "Review states",
  intro: "Review jobs and saved results. Each state shows a record with the latest reported timestamp.",
  fixtureIntro: "The preview uses synthetic jobs. Connect to a real CLI server to review your jobs and saved results.",
  connection: "Job list",
  checking: "Checking the connection…",
  refresh: "Refresh states",
  ready: "Connected to the job server",
  fixtureReady: "Connected to the demo fixture",
  count: (count: number) => `${count} ${count === 1 ? "job" : "jobs"} reported`,
  tied: (count: number) => `${count} share this timestamp`,
  staleEmpty: "No jobs were reported in the last snapshot.",
  working: "In progress",
  results: "Results",
  problems: "Problems",
  absent: "No matching job was reported.",
  resultUnavailable: "This job has no reported output or warning counts.",
  noDiagnostic: "The server didn’t include a diagnosis. Open the result to see what’s available.",
  viewJob: (op: string) => `Open Jobs to see ${op}`,
  viewResult: (op: string) => `View result for ${op}`,
  jobLink: "Open Jobs",
  notRecorded: "Not recorded in Jobs",
  boundaries: "Checks that refuse a submission before it starts don’t create a job. Library, viewer and phone states aren’t reported here.",
};
