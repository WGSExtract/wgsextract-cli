import type { GenomeFile, Person } from "./library.ts";
import type { Job } from "./jobs/api.ts";
import { appDocumentTitle, referenceSection, type ReferenceSection } from "./references/routes.ts";
import { accessText } from "./routes/access/text.ts";
import type { ViewerEntry } from "./routes/access/viewer.ts";
import { learnHref, learnLocation } from "./routes/learn/routes.ts";
import { assignmentFiles, personHref } from "./routes/library/model.ts";
import { canonicalizeRoute, routeHref, useNamesInLinks, type ParsedRoute } from "./router.ts";
import { saveDesktopState, type Theme } from "./settings/api.ts";
import { resolveBySlug, resolveJobRoute } from "./slugs.ts";
import { text } from "./strings.ts";

export type ActiveAppScreen = "overlay" | "jobs" | "library" | "person" | "other";

export interface ResolvedAppRoute {
  activeScreen: ActiveAppScreen;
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
  personAmbiguous: boolean;
  convertAmbiguous: boolean;
  convertFileAmbiguous: boolean;
  ancestryAmbiguous: boolean;
  ancestryFileAmbiguous: boolean;
  addAmbiguous: boolean;
  jobId?: string;
  jobResolving: boolean;
  jobAmbiguous: boolean;
  learn: ReturnType<typeof learnLocation>;
  refSection: ReferenceSection | null;
  pageWidth: "wide" | "narrow" | "standard";
  back?: { label: string; href: string };
  canonicalHref?: string;
  canonicalDependencyFrom?: string;
  title: string;
}

export function resolveAppRoute(input: {
  route: string;
  liveRoute?: string;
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
  const {
    route,
    liveRoute,
    parsed,
    people,
    unassigned,
    jobs,
    jobsUpdated,
    viewerEntry,
    adding,
    toolSettings,
    dependencyFrom,
  } = input;

  const selectionLookup = resolveBySlug(people, parsed.personSlug);
  const selection = selectionLookup.status === "matched" ? selectionLookup.item : undefined;
  const guidedPersonLookup = resolveBySlug(people, parsed.dnaTest?.personSlug);
  const guidedPerson = guidedPersonLookup.status === "matched" ? guidedPersonLookup.item : undefined;
  const dnaFormKey = guidedPerson ? `dna-test/${guidedPerson.id}` : "dna-test";
  const addPersonLookup = resolveBySlug(people, parsed.addPersonSlug);
  const initialPerson = addPersonLookup.status === "matched" ? addPersonLookup.item.id : undefined;
  const assignFileLookup = resolveBySlug(unassigned, parsed.assignFileSlug);
  const assignFile = assignFileLookup.status === "matched" ? assignFileLookup.item : undefined;
  const initialFiles = assignmentFiles(unassigned, assignFile);
  const convertPersonLookup = resolveBySlug(people, parsed.convert?.personSlug);
  const convertPerson = convertPersonLookup.status === "matched" ? convertPersonLookup.item : undefined;
  const convertFileLookup =
    convertPerson && parsed.convert?.fileSlug
      ? resolveBySlug(convertPerson.files, parsed.convert.fileSlug)
      : ({ status: "empty" } as const);
  const convertFileAmbiguous = convertFileLookup.status === "ambiguous";
  const convertFile =
    convertPerson && parsed.convert?.fileSlug && !convertFileAmbiguous
      ? convertFileLookup.status === "matched"
        ? convertFileLookup.item.id
        : parsed.convert.fileSlug
      : undefined;
  const ancestryPersonLookup = resolveBySlug(people, parsed.ancestry?.personSlug);
  const ancestryPerson = ancestryPersonLookup.status === "matched" ? ancestryPersonLookup.item : undefined;
  const ancestryFileLookup =
    ancestryPerson && parsed.ancestry?.fileSlug
      ? resolveBySlug(ancestryPerson.files, parsed.ancestry.fileSlug)
      : ({ status: "empty" } as const);
  const ancestryFileAmbiguous = ancestryFileLookup.status === "ambiguous";
  const ancestryFile =
    ancestryPerson && parsed.ancestry?.fileSlug && !ancestryFileAmbiguous
      ? ancestryFileLookup.status === "matched"
        ? ancestryFileLookup.item.id
        : parsed.ancestry.fileSlug
      : undefined;

  const personAmbiguous =
    selectionLookup.status === "ambiguous" ||
    guidedPersonLookup.status === "ambiguous" ||
    convertPersonLookup.status === "ambiguous" ||
    ancestryPersonLookup.status === "ambiguous";
  const convertAmbiguous = convertPersonLookup.status === "ambiguous" || convertFileAmbiguous;
  const ancestryAmbiguous = ancestryPersonLookup.status === "ambiguous" || ancestryFileAmbiguous;
  const addAmbiguous = addPersonLookup.status === "ambiguous" || assignFileLookup.status === "ambiguous";

  const jobSlug = parsed.jobSlug;
  const jobLookup = resolveJobRoute(jobSlug, jobs, jobsUpdated !== undefined);
  const jobAmbiguous = jobLookup.status === "ambiguous";
  const jobId = jobLookup.status === "matched" ? jobLookup.id : undefined;
  const jobResolving = jobLookup.status === "resolving";

  const learn = learnLocation(route);
  const refSection = referenceSection(route);
  const activeScreen: ActiveAppScreen =
    viewerEntry || dependencyFrom
      ? "overlay"
      : refSection || toolSettings || jobAmbiguous || jobResolving || jobId || parsed.statesRoute
        ? "other"
        : parsed.jobsRoute
          ? "jobs"
          : parsed.tools ||
              parsed.dnaTest ||
              parsed.convert ||
              parsed.access ||
              learn ||
              parsed.ancestry ||
              parsed.settings ||
              adding
            ? "other"
            : selection
              ? "person"
              : !parsed.personSlug
                ? "library"
                : "other";
  const pageWidth =
    viewerEntry || parsed.access === "viewer"
      ? "wide"
      : parsed.settings || parsed.jobsRoute || adding || parsed.dnaTest || parsed.convert || parsed.access === "phone"
        ? "narrow"
        : "standard";
  let back: { label: string; href: string } | undefined;
  if (viewerEntry) {
    const t = accessText.viewer;
    const label = viewerEntry.backLabel
      ? viewerEntry.backLabel
      : selection?.name
        ? t.backTo(selection.name)
        : viewerEntry.source === "result" || viewerEntry.source === "job-input"
          ? t.backToResult
          : t.back;
    back = { label, href: "" };
  } else if (jobSlug) back = { label: text.jobs, href: "/next/jobs" };
  else if (parsed.statesRoute) back = { label: text.settings, href: "/next/settings" };
  else if (learn && learn.page !== "index") back = { label: text.learn, href: learnHref() };
  else {
    const parent = adding
      ? people.find((person) => person.id === initialPerson)
      : (guidedPerson ?? convertPerson ?? ancestryPerson);
    if (parent) back = { label: parent.name, href: personHref(parent) };
    else if (parsed.personSlug || adding) back = { label: text.library, href: "/next/" };
  }

  const entities = { people, unassigned };
  const canonicalTarget = canonicalizeRoute(liveRoute ?? route, entities);
  const canonicalHref = canonicalTarget ? routeHref(canonicalTarget) : undefined;
  const canonicalDependencyFrom = dependencyFrom
    ? (canonicalizeRoute(dependencyFrom, entities, false) ?? dependencyFrom)
    : undefined;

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
    personName: selection ? (useNamesInLinks() ? selection.name : text.person) : undefined,
  });

  return {
    activeScreen,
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
    personAmbiguous,
    convertAmbiguous,
    convertFileAmbiguous,
    ancestryAmbiguous,
    ancestryFileAmbiguous,
    addAmbiguous,
    jobId,
    jobResolving,
    jobAmbiguous,
    learn,
    refSection,
    pageWidth,
    back,
    canonicalHref,
    canonicalDependencyFrom,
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
