import type { Job } from "../jobs/api.ts";
import { statesText } from "../jobs/states.ts";
import { accessText, type DesktopAccessPage } from "../routes/access/text.ts";
import { settingsText } from "../settings/strings.ts";
import { text } from "../strings.ts";
import { referenceText } from "./strings.ts";

export const referenceGenomesRoute = "references/genomes";
export const referenceDataRoute = "references/data";
export const referenceExamplesRoute = "references/examples";
export const programsRoute = "programs";

export type ReferenceSection = "genomes" | "data" | "examples";

export function referenceSection(route: string): ReferenceSection | null {
  const path = route.split("?")[0];
  if (path === referenceGenomesRoute) return "genomes";
  if (path === referenceDataRoute) return "data";
  if (path === referenceExamplesRoute) return "examples";
  return null;
}

export function referenceGenomeHref(code?: string): string {
  return code ? `/next/${referenceGenomesRoute}?genome=${encodeURIComponent(code)}` : `/next/${referenceGenomesRoute}`;
}

export function referenceRevisionFromJobs(jobs: readonly Job[]): string {
  return jobs
    .filter((job) => job.status === "succeeded" && ["ref/get", "ref/index", "ref/check", "ref/remove"].includes(job.op))
    .map((job) => job.id)
    .sort()
    .join(",");
}

export function appDocumentTitle(flags: {
  route: string;
  viewerOpen: boolean;
  toolSettings: boolean;
  settings: boolean;
  reportIssue?: boolean;
  refSection: ReferenceSection | null;
  statesRoute: boolean;
  jobsRoute: boolean;
  tasks: boolean;
  taskName?: string;
  learn: boolean;
  access: DesktopAccessPage | null;
  adding: boolean;
  fileName?: string;
  personName?: string;
}): string {
  const title =
    flags.route === "setup"
      ? settingsText.setup
      : flags.toolSettings
        ? text.programTools
        : flags.reportIssue
          ? text.reportIssue
          : flags.settings
            ? text.settings
            : flags.refSection === "examples"
              ? referenceText.examples
              : flags.refSection === "genomes"
                ? text.referenceGenomes
                : flags.refSection === "data"
                  ? text.references
                  : flags.statesRoute
                    ? statesText.title
                    : flags.jobsRoute
                      ? text.jobs
                      : flags.tasks
                        ? text.allTools
                        : flags.taskName
                          ? flags.taskName
                          : flags.learn
                            ? text.learn
                            : flags.access
                              ? accessText[flags.access].title
                              : flags.adding
                                ? text.add
                                : (flags.fileName ?? flags.personName ?? text.library);
  return `${flags.viewerOpen ? accessText.viewer.title : title} · ${text.title}`;
}
