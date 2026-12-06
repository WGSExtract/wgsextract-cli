import type { GenomeFile, Person } from "./library.ts";
import type { Job } from "./jobs/api.ts";
import { appDocumentTitle, referenceSection, type ReferenceSection } from "./references/routes.ts";
import { viewerReturnLabel, type ViewerEntry } from "./routes/access/viewer.ts";
import { learnHref, learnLocation } from "./routes/learn/routes.ts";
import { assignmentFiles, dnaTestHref, guidedFileHref, personHref } from "./routes/library/model.ts";
import type { ParsedRoute } from "./router.ts";
import { saveDesktopState, type Theme } from "./settings/api.ts";
import { findBySlug, isShortJobSlug, resolveJobId } from "./slugs.ts";
import { text } from "./strings.ts";

export interface ResolvedAppRoute {
  selection?: Person;
  guidedPerson?: Person;
  dnaFormKey: string;
  initialPerson?: string;
  assignFile?: GenomeFile;
  initialFiles: ReturnType<typeof assignmentFiles>;
  convertPerson?: Person;
  convertFile?: string;
  ancestryPerson?: Person;
  ancestryFile?: string;
  jobId?: string;
  jobResolving: boolean;
  learn: ReturnType<typeof learnLocation>;
  refSection: ReferenceSection | null;
  pageWidth: "wide" | "narrow" | "standard";
  back?: { label: string; href: string };
  canonicalHref?: string;
  title: string;
}

export function resolveAppRoute(input: {
  route: string;
  parsed: ParsedRoute;
  people: readonly Person[];
  unassigned: GenomeFile[];
  jobs: Iterable<Job>;
  jobsUpdated: number | undefined;
  viewerEntry?: ViewerEntry;
  adding: boolean;
  toolSettings: boolean;
  dependencyFrom?: string;
}): ResolvedAppRoute {
  const { route, parsed, people, unassigned, jobs, jobsUpdated, viewerEntry, adding, toolSettings, dependencyFrom } =
    input;
  const selection = findBySlug(people, parsed.personSlug);
  const guidedPerson = findBySlug(people, parsed.dnaTest?.personSlug);
  const dnaFormKey = guidedPerson ? `dna-test/${guidedPerson.id}` : "dna-test";
  const initialPerson = findBySlug(people, parsed.addPersonSlug)?.id;
  const assignFile = findBySlug(unassigned, parsed.assignFileSlug);
  const initialFiles = assignmentFiles(unassigned, assignFile);
  const convertPerson = findBySlug(people, parsed.convert?.personSlug);
  const convertFile =
    convertPerson && parsed.convert?.fileSlug
      ? (findBySlug(convertPerson.files, parsed.convert.fileSlug)?.id ?? parsed.convert.fileSlug)
      : undefined;
  const ancestryPerson = findBySlug(people, parsed.ancestry?.personSlug);
  const ancestryFile =
    ancestryPerson && parsed.ancestry?.fileSlug
      ? (findBySlug(ancestryPerson.files, parsed.ancestry.fileSlug)?.id ?? parsed.ancestry.fileSlug)
      : undefined;

  const jobSlug = parsed.jobSlug;
  const resolvedJobId = jobSlug ? resolveJobId(jobSlug, jobs) : undefined;
  const jobId = jobSlug
    ? (resolvedJobId ?? (jobsUpdated !== undefined || !isShortJobSlug(jobSlug) ? jobSlug : undefined))
    : undefined;
  const jobResolving = Boolean(jobSlug) && jobId === undefined;

  const learn = learnLocation(route);
  const refSection = referenceSection(route);
  const pageWidth =
    viewerEntry || parsed.access === "viewer"
      ? "wide"
      : parsed.settings || parsed.jobsRoute || adding || parsed.dnaTest || parsed.convert || parsed.access === "phone"
        ? "narrow"
        : "standard";
  let back: { label: string; href: string } | undefined;
  if (viewerEntry) back = { label: viewerReturnLabel(viewerEntry, selection?.name), href: "" };
  else if (jobSlug) back = { label: text.jobs, href: "/next/jobs" };
  else if (parsed.statesRoute) back = { label: text.settings, href: "/next/settings" };
  else if (learn && learn.page !== "index") back = { label: text.learn, href: learnHref() };
  else {
    const parent = adding
      ? people.find((person) => person.id === initialPerson)
      : (guidedPerson ?? convertPerson ?? ancestryPerson);
    if (parent) back = { label: parent.name, href: personHref(parent) };
    else if (parsed.personSlug || adding) back = { label: text.library, href: "/next/" };
  }

  let canonicalHref: string | undefined;
  if (!dependencyFrom) {
    if (selection && parsed.personSlug) {
      canonicalHref = personHref(selection);
    } else if (ancestryPerson && parsed.ancestry?.personSlug) {
      const file = ancestryFile ? ancestryPerson.files.find((item) => item.id === ancestryFile) : undefined;
      if (!parsed.ancestry.fileSlug || file) canonicalHref = guidedFileHref("ancestry", ancestryPerson, file);
    } else if (convertPerson && parsed.convert?.personSlug) {
      const file = convertFile ? convertPerson.files.find((item) => item.id === convertFile) : undefined;
      if (!parsed.convert.fileSlug || file) canonicalHref = guidedFileHref("convert", convertPerson, file);
    } else if (guidedPerson && parsed.dnaTest?.personSlug) {
      canonicalHref = dnaTestHref(guidedPerson);
    }
  }

  const title = appDocumentTitle({
    route,
    viewerOpen: Boolean(viewerEntry),
    toolSettings,
    settings: parsed.settings,
    refSection,
    statesRoute: parsed.statesRoute,
    jobsRoute: parsed.jobsRoute,
    tools: parsed.tools,
    guided: Boolean(parsed.dnaTest),
    ancestry: Boolean(parsed.ancestry),
    learn: Boolean(learn),
    access: parsed.access,
    convert: Boolean(parsed.convert),
    adding,
    personName: selection?.name,
  });

  return {
    selection,
    guidedPerson,
    dnaFormKey,
    initialPerson,
    assignFile,
    initialFiles,
    convertPerson,
    convertFile,
    ancestryPerson,
    ancestryFile,
    jobId,
    jobResolving,
    learn,
    refSection,
    pageWidth,
    back,
    canonicalHref,
    title,
  };
}

export function createStateSaver(demo: boolean, getGeneration: () => number | undefined, signal: AbortSignal) {
  let queue = Promise.resolve();
  return (patch: Record<string, unknown>) => {
    if (demo) return;
    const generation = getGeneration();
    queue = queue.then(() => saveDesktopState(patch, generation, signal)).catch(() => {});
  };
}

export function readThemePreference(): Theme {
  try {
    const saved = localStorage.getItem("wgse-next-theme");
    if (saved === "system" || saved === "light" || saved === "dark") return saved;
  } catch {
    /* The system setting works even with storage disabled. */
  }
  return "system";
}

export function writeThemePreference(next: Theme): void {
  try {
    localStorage.setItem("wgse-next-theme", next);
  } catch {
    /* In-memory only. */
  }
}
