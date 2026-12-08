import type { ActiveAppScreen } from "../app-routing.ts";
import type { GenomeFile, Person } from "../library.ts";
import { active, groupJobs, userJobs, type Job, type Progress } from "./api.ts";
import { jobSubjects, pathKey, type JobSubject } from "./subjects.ts";

export type RailJob = { job: Job; subject: JobSubject };
export type BatchProgress = { label: string; complete: number; total: number };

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
  const withPeople = live.filter((job) => subjectFor(job).people.length > 0);
  const otherWork = live.filter((job) => subjectFor(job).people.length === 0 && job.kind !== "query");
  const queries = live.filter((job) => subjectFor(job).people.length === 0 && job.kind === "query");
  const runningJobs: RailJob[] = [...withPeople, ...otherWork, ...queries].map((job) => ({
    job,
    subject: subjectFor(job),
  }));
  const running = runningJobs[0];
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
    running,
    runningJobs,
  };
}

export type ActiveWork = ReturnType<typeof activeWork>;

function addPendingFileJobs(files: readonly GenomeFile[], jobs: ReadonlyMap<string, Job>, target: Set<string>) {
  for (const file of files) {
    if (file.status !== "being_made" || !file.job) continue;
    const job = jobs.get(file.job);
    if (job && active(job)) target.add(job.id);
  }
}

/** Lists job IDs whose progress is already rendered in the main view so the sidebar hides duplicates. */
export function screenProgressVisibility(input: {
  screen: ActiveAppScreen;
  loadState: "loading" | "error" | "unavailable" | "ready";
  selection?: Person;
  people: readonly Person[];
  unassigned: readonly GenomeFile[];
  rail: ActiveWork;
  jobs: ReadonlyMap<string, Job>;
  claimedIds?: ReadonlySet<string>;
}): { jobIds: Set<string>; hidesBatchProgress: boolean } {
  const { screen, loadState, selection, people, unassigned, rail, jobs, claimedIds } = input;
  if (screen === "overlay") return { jobIds: new Set<string>(), hidesBatchProgress: false };
  const jobIds = new Set<string>(claimedIds);
  if (screen === "jobs") {
    for (const { job } of rail.runningJobs) jobIds.add(job.id);
    return { jobIds, hidesBatchProgress: false };
  }
  if (screen === "person" && loadState === "ready" && selection) {
    const work = rail.byPerson.get(selection.id);
    if (work?.op === "reads/realign" && active(work)) jobIds.add(work.id);
    return { jobIds, hidesBatchProgress: false };
  }
  if (screen === "library" && loadState === "ready" && (people.length > 0 || unassigned.length > 0)) {
    for (const person of people) {
      const work = rail.activeByPerson.get(person.id);
      if (work && active(work)) jobIds.add(work.id);
      addPendingFileJobs(person.files, jobs, jobIds);
    }
    addPendingFileJobs(unassigned, jobs, jobIds);
    return { jobIds, hidesBatchProgress: true };
  }
  return { jobIds, hidesBatchProgress: false };
}

export function sidebarRunningJob(rail: ActiveWork, hiddenJobIds: ReadonlySet<string>): RailJob | undefined {
  return rail.runningJobs.find(({ job }) => !hiddenJobIds.has(job.id));
}

export function sidebarLiveWork(
  rail: ActiveWork,
  jobs: { readonly jobs: ReadonlyMap<string, Job>; progress: (job: Job) => Progress | undefined },
  resolved: { activeScreen: ActiveAppScreen; selection?: Person },
  loadState: "loading" | "error" | "unavailable" | "ready",
  people: readonly Person[],
  unassigned: readonly GenomeFile[],
  batchProgress: BatchProgress | undefined,
  claimedIds?: ReadonlySet<string>
): { running?: RailJob; batchProgress?: BatchProgress } {
  const { jobIds, hidesBatchProgress } = screenProgressVisibility({
    screen: resolved.activeScreen,
    loadState,
    selection: resolved.selection,
    people,
    unassigned,
    rail,
    jobs: jobs.jobs,
    claimedIds,
  });
  if (batchProgress) return hidesBatchProgress ? {} : { batchProgress };
  const candidate = sidebarRunningJob(rail, jobIds);
  if (!candidate) return {};
  return { running: { ...candidate, job: { ...candidate.job, progress: jobs.progress(candidate.job) } } };
}
