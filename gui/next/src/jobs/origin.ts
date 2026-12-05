import { message } from "../locale.ts";

type Surface = "tools" | "person" | "library" | "guided" | "references" | "batch";

export type SubmissionOrigin = { surface: Surface; people?: string[] };
export type JobOrigin = {
  surface: Surface | "api" | "automatic";
  people?: string[];
  position?: number;
  total?: number;
};

export function originHeader(origin: SubmissionOrigin) {
  const people = [...new Set(origin.people)]
    .map((name) => Array.from(name.replace(/\p{C}/gu, "").trim()).slice(0, 96).join(""))
    .filter(Boolean)
    .slice(0, 4);
  const header = encodeURIComponent(JSON.stringify({ surface: origin.surface, people }));
  return header.length <= 2048 ? header : encodeURIComponent(JSON.stringify({ surface: origin.surface }));
}

export function originLabel(job: { origin?: JobOrigin; rerun_of?: string }, name?: string) {
  if (job.rerun_of) return message("next.jobs.origin.rerun", { id: job.rerun_of });
  const origin = job.origin;
  if (!origin) return "";
  switch (origin.surface) {
    case "api":
      return message("next.jobs.origin.api");
    case "automatic":
      return message("next.jobs.origin.automatic");
    case "batch":
      return origin.position && origin.total
        ? message("next.jobs.origin.batchPosition", { position: origin.position, total: origin.total })
        : message("next.jobs.origin.batch");
    case "person": {
      const person = origin.people?.[0] ?? name;
      return person ? message("next.jobs.origin.namedPerson", { person }) : message("next.jobs.origin.person");
    }
    case "tools":
      return message("next.jobs.origin.tools");
    case "library":
      return message("next.jobs.origin.library");
    case "guided":
      return message("next.jobs.origin.guided");
    case "references":
      return message("next.jobs.origin.references");
  }
}
