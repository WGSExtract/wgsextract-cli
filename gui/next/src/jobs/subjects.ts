import type { GenomeFile, Person } from "../library.ts";
import { formatList, message } from "../locale.ts";
import type { Job } from "./api.ts";
import { jobOwners, jobTitle } from "./details.ts";

export type JobSubject = { people: Person[]; paths: string[] };

const windowsPath = /^[A-Za-z]:[\\/]|^\\\\/;

function pathParts(path: string) {
  return path.split(windowsPath.test(path) ? /[/\\]/ : "/").filter(Boolean);
}

export function fileName(path: string) {
  return pathParts(path).at(-1) ?? path;
}

export function pathKey(path: string) {
  return windowsPath.test(path) ? path.replaceAll("\\", "/").toLowerCase() : path;
}

export function inputNames(paths: string[]) {
  const groups = new Map<string, string[]>();
  const labels = new Map<string, string>();
  for (const path of new Set(paths)) {
    const name = fileName(path);
    const group = groups.get(name) ?? [];
    group.push(path);
    groups.set(name, group);
  }
  for (const group of groups.values()) {
    if (group.length < 2) continue;
    const counts = new Map<string, number>();
    const suffixes = group.map((path) => {
      const parts = pathParts(path);
      return parts.map((_, i) => parts.slice(-i - 1).join("/"));
    });
    for (const names of suffixes) for (const name of names) counts.set(name, (counts.get(name) ?? 0) + 1);
    group.forEach((path, i) => {
      const distinct = suffixes[i]?.find((name) => counts.get(name) === 1);
      labels.set(path, distinct ?? path);
    });
  }
  return (path: string) => labels.get(path) ?? fileName(path);
}

export function jobSubjects(people: readonly Person[], inventory: readonly GenomeFile[]) {
  const owners = jobOwners(people, true, inventory);
  const byPath = new Map<string, Person | undefined>();
  const byName = new Map<string, Person | undefined>();
  const files = new Map(inventory.map((file) => [file.id, file]));
  for (const person of people) {
    const nameKey = person.name.trim().toLowerCase();
    if (nameKey) {
      if (!byName.has(nameKey)) byName.set(nameKey, person);
      else if (byName.get(nameKey)?.id !== person.id) byName.set(nameKey, undefined);
    }
    for (const file of person.files) {
      files.set(file.id, file);
      const path = file.location ?? file.path;
      if (!path) continue;
      const key = pathKey(path);
      if (!byPath.has(key)) byPath.set(key, person);
      else if (byPath.get(key)?.id !== person.id) byPath.set(key, undefined);
    }
  }
  const legacyPaths = new Map<string, Set<string>>();
  for (const file of files.values()) {
    const job = file.active_job ?? (file.person_sources_complete ? file.job : undefined);
    if (!job || !owners.get(job)) continue;
    for (const id of file.active_job ? [file.id] : (file.source_ids ?? [])) {
      const target = files.get(id);
      const path = target?.location ?? target?.path;
      if (path) {
        const paths = legacyPaths.get(job) ?? new Set<string>();
        paths.add(path);
        legacyPaths.set(job, paths);
      }
    }
  }
  const matchOriginPeople = (job: Job): Person[] => {
    if (job.lane === "download" || job.inputs?.sample_selected || !job.origin?.people?.length) return [];
    const matched = new Map<string, Person>();
    for (const raw of job.origin.people) {
      const person = byName.get(raw.trim().toLowerCase());
      if (person) matched.set(person.id, person);
    }
    return [...matched.values()];
  };
  return (job: Job): JobSubject => {
    if (!job.inputs?.paths.length) {
      const owner = owners.get(job.id);
      const subjectPeople = owner ? [owner] : matchOriginPeople(job);
      return { people: subjectPeople, paths: [...(legacyPaths.get(job.id) ?? [])] };
    }
    const matched = new Map<string, Person>();
    if (!job.inputs.sample_selected) {
      for (const path of job.inputs.paths) {
        const person = byPath.get(pathKey(path));
        if (person) matched.set(person.id, person);
      }
      if (!matched.size) {
        const owner = owners.get(job.id);
        if (owner) matched.set(owner.id, owner);
        else for (const person of matchOriginPeople(job)) matched.set(person.id, person);
      }
    }
    return { people: [...matched.values()], paths: job.inputs.paths };
  };
}

export function subjectTitle(job: Job, subject: JobSubject) {
  const names = subject.people.map(({ name }) => name);
  return jobTitle(job, names.length ? formatList(names, { type: "unit", style: "short" }) : undefined);
}

export function inputLabel(paths: string[], batch = false, nameFor = fileName) {
  const names = paths.slice(0, 2).map(nameFor);
  if (paths.length > names.length) names.push(message("next.jobs.moreInputs", { count: paths.length - names.length }));
  if (batch) names.unshift(message("next.jobs.batchMember"));
  return names.join(" · ");
}

export function jobLabel(title: string, inputs: string) {
  return inputs ? `${title} · ${inputs}` : title;
}
