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
import { taskById } from "./tasks/registry.ts";
import { tasksHref } from "./tasks/routes.ts";

// Guided pages laid out for reading rather than for wide option forms.
const narrowTasks = new Set(["microarray", "convert", "hirisplex-s"]);

export type ActiveAppScreen = "overlay" | "jobs" | "library" | "person" | "file" | "other";

export interface ResolvedAppRoute {
  activeScreen: ActiveAppScreen;
  selection?: Person;
  /** The person a `people/<person>/files/<file>` route belongs to. */
  filePerson?: Person;
  /** The file resolved by `people/<person>/files/<file>` or `files/<file>`. */
  file?: GenomeFile;
  /** The person a `task/<task>/<person>` or `gene/<person>` route names. */
  taskPerson?: Person;
  /** The file id, or the verbatim segment when it doesn't match one of the person's files. */
  taskFile?: string;
  /** The person a `tasks/<person>` route names. */
  tasksPerson?: Person;
  dnaFormKey: string;
  initialPerson?: string;
  assignFile?: GenomeFile;
  initialFiles: ReturnType<typeof assignmentFiles>;
  personAmbiguous: boolean;
  fileAmbiguous: boolean;
  taskAmbiguous: boolean;
  addAmbiguous: boolean;
  jobId?: string;
  jobResolving: boolean;
  jobAmbiguous: boolean;
  learn: ReturnType<typeof learnLocation>;
  refSection: ReferenceSection | null;
  pageWidth: "wide" | "inventory" | "narrow" | "standard";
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
  const filePersonLookup = resolveBySlug(people, parsed.fileRoute?.personSlug);
  const filePerson = filePersonLookup.status === "matched" ? filePersonLookup.item : undefined;
  const fileLookup = parsed.fileRoute
    ? parsed.fileRoute.personSlug
      ? filePerson
        ? resolveBySlug(filePerson.files, parsed.fileRoute.fileSlug)
        : ({ status: "not_found" } as const)
      : resolveBySlug(unassigned, parsed.fileRoute.fileSlug)
    : ({ status: "empty" } as const);
  const file = fileLookup.status === "matched" ? fileLookup.item : undefined;
  const fileAmbiguous = filePersonLookup.status === "ambiguous" || fileLookup.status === "ambiguous";
  const taskSection = parsed.task ?? parsed.gene;
  const taskPersonSlug = taskSection?.personSlug === "unassigned" ? undefined : taskSection?.personSlug;
  const taskPersonLookup = resolveBySlug(people, taskPersonSlug);
  const taskPerson = taskPersonLookup.status === "matched" ? taskPersonLookup.item : undefined;
  const taskFileLookup =
    taskPerson && taskSection?.fileSlug
      ? resolveBySlug(taskPerson.files, taskSection.fileSlug)
      : taskSection?.personSlug === "unassigned" && taskSection.fileSlug
        ? resolveBySlug(unassigned, taskSection.fileSlug)
        : ({ status: "empty" } as const);
  const taskFile =
    (taskPerson || taskSection?.personSlug === "unassigned") &&
    taskSection?.fileSlug &&
    taskFileLookup.status !== "ambiguous"
      ? taskFileLookup.status === "matched"
        ? taskFileLookup.item.id
        : taskSection.fileSlug
      : undefined;
  const tasksPersonLookup = resolveBySlug(people, parsed.tasks?.personSlug);
  const tasksPerson = tasksPersonLookup.status === "matched" ? tasksPersonLookup.item : undefined;
  const dnaFormKey = taskPerson ? `dna-test/${taskPerson.id}` : "dna-test";
  const addPersonLookup = resolveBySlug(people, parsed.addPersonSlug);
  const initialPerson = addPersonLookup.status === "matched" ? addPersonLookup.item.id : undefined;
  const assignFileLookup = resolveBySlug(unassigned, parsed.assignFileSlug);
  const assignFile = assignFileLookup.status === "matched" ? assignFileLookup.item : undefined;
  const initialFiles = assignmentFiles(unassigned, assignFile);

  const taskAmbiguous = taskPersonLookup.status === "ambiguous" || taskFileLookup.status === "ambiguous";
  const personAmbiguous =
    selectionLookup.status === "ambiguous" ||
    taskPersonLookup.status === "ambiguous" ||
    tasksPersonLookup.status === "ambiguous";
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
          : parsed.tasks ||
              parsed.task ||
              parsed.gene ||
              parsed.access ||
              learn ||
              parsed.settings ||
              parsed.reportIssue ||
              adding
            ? "other"
            : selection
              ? "person"
              : file
                ? "file"
                : !parsed.personSlug && !parsed.fileRoute
                  ? "library"
                  : "other";
  const pageWidth =
    viewerEntry || parsed.access === "viewer"
      ? "wide"
      : refSection === "genomes" || refSection === "data" || toolSettings
        ? "inventory"
        : parsed.settings ||
            parsed.reportIssue ||
            parsed.jobsRoute ||
            adding ||
            (parsed.task && narrowTasks.has(parsed.task.id))
          ? "narrow"
          : "standard";
  let back: { label: string; href: string } | undefined;
  if (viewerEntry) {
    const t = accessText.viewer;
    const ownerName = selection?.name ?? filePerson?.name;
    const label = viewerEntry.backLabel
      ? viewerEntry.backLabel
      : ownerName
        ? t.backTo(ownerName)
        : viewerEntry.source === "result" || viewerEntry.source === "job-input"
          ? t.backToResult
          : t.back;
    back = { label, href: "" };
  } else if (jobSlug) back = { label: text.jobs, href: "/next/jobs" };
  else if (parsed.statesRoute) back = { label: text.settings, href: "/next/settings" };
  else if (learn && learn.page !== "index") back = { label: text.learn, href: learnHref() };
  else if (parsed.fileRoute) {
    back = filePerson
      ? { label: filePerson.name, href: personHref(filePerson) }
      : { label: text.library, href: "/next/" };
  } else {
    const parent = adding ? people.find((person) => person.id === initialPerson) : (taskPerson ?? tasksPerson);
    if (parent) back = { label: parent.name, href: personHref(parent) };
    else if (parsed.task) back = { label: text.allTools, href: tasksHref() };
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
    reportIssue: parsed.reportIssue,
    refSection,
    statesRoute: parsed.statesRoute,
    jobsRoute: parsed.jobsRoute,
    tasks: Boolean(parsed.tasks),
    taskName: parsed.gene ? taskById("gene")?.name : taskById(parsed.task?.id)?.name,
    learn: Boolean(learn),
    access: parsed.access,
    adding,
    fileName: file ? (useNamesInLinks() ? file.name : text.file) : parsed.fileRoute ? text.file : undefined,
    personName: selection ? (useNamesInLinks() ? selection.name : text.person) : undefined,
  });

  return {
    activeScreen,
    selection,
    filePerson,
    file,
    taskPerson,
    taskFile,
    tasksPerson,
    dnaFormKey,
    initialPerson,
    assignFile,
    initialFiles,
    personAmbiguous,
    fileAmbiguous,
    taskAmbiguous,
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
