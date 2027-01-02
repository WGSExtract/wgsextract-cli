import { ensureCatalogueSection } from "./locale.ts";
import { parseRoute } from "./router.ts";
import { learnLocation } from "./routes/learn/routes.ts";
import { referenceSection } from "./references/routes.ts";
import * as toolSettingsRoutes from "./settings/dependency-route.ts";

export interface LazyComponent<T> {
  readonly current: T | undefined;
  load(): Promise<T>;
}

export function makeLazy<T>(factory: () => Promise<{ default: T }>): LazyComponent<T> {
  let cached: T | undefined;
  let pending: Promise<T> | undefined;
  return {
    get current() {
      return cached;
    },
    load() {
      if (cached) return Promise.resolve(cached);
      pending ??= factory()
        .then((mod) => {
          cached = mod.default;
          return cached;
        })
        .catch((error) => {
          pending = undefined;
          throw error;
        });
      return pending;
    },
  };
}

export const PersonPageRoute = makeLazy(() => import("./routes/library/PersonPage.svelte"));
export const FileDetailPageRoute = makeLazy(() => import("./routes/library/FileDetailPage.svelte"));
export const AboutDialogView = makeLazy(() => import("./AboutDialog.svelte"));
export const BatchSheetView = makeLazy(() => import("./batch/BatchSheet.svelte"));
export const FixReviewView = makeLazy(() => import("./routes/library/FixReview.svelte"));
export const LibraryDialogView = makeLazy(() => import("./LibraryDialog.svelte"));
export const AddGenomeRoute = makeLazy(() => import("./AddGenome.svelte"));
export const DesktopAccessRoute = makeLazy(() => import("./routes/access/DesktopAccess.svelte"));
export const JobResultRoute = makeLazy(() => import("./jobs/JobResult.svelte"));
export const JobsPageRoute = makeLazy(() => import("./jobs/JobsPage.svelte"));
export const LearnPageRoute = makeLazy(async () => {
  const [mod] = await Promise.all([import("./routes/learn/LearnPage.svelte"), ensureCatalogueSection("learn")]);
  return mod;
});
export const ReferencesRoute = makeLazy(() => import("./references/References.svelte"));
export const ReportIssuePanelRoute = makeLazy(() => import("./settings/ReportIssuePanel.svelte"));
export const ReportIssuePageRoute = makeLazy(() => import("./settings/ReportIssuePage.svelte"));
export const SettingsPageRoute = makeLazy(() => import("./settings/SettingsPage.svelte"));
export const StatesPageRoute = makeLazy(() => import("./jobs/StatesPage.svelte"));
export const TaskRouteView = makeLazy(async () => {
  const [mod] = await Promise.all([import("./tasks/TaskRoute.svelte"), ensureCatalogueSection("tasks")]);
  return mod;
});
export const ToolsRoute = makeLazy(() => import("./settings/Tools.svelte"));
export const ViewerViewRoute = makeLazy(() => import("./routes/access/ViewerView.svelte"));

export function preloadRoute(fragment: string): Promise<unknown> {
  const parsed = parseRoute(fragment);
  if (parsed.isLibrary) return Promise.resolve();
  if (parsed.fileRoute) return FileDetailPageRoute.load();
  if (parsed.personSlug) return PersonPageRoute.load();
  if (referenceSection(parsed.path)) return ReferencesRoute.load();
  if (toolSettingsRoutes.isToolSettingsRoute(fragment) || toolSettingsRoutes.dependencyLocation(fragment)) {
    return ToolsRoute.load();
  }
  if (parsed.reportIssue) return ReportIssuePageRoute.load();
  if (parsed.settings) return SettingsPageRoute.load();
  if (parsed.statesRoute) return StatesPageRoute.load();
  if (parsed.jobSlug) return JobResultRoute.load();
  if (parsed.jobsRoute) return JobsPageRoute.load();
  if (parsed.tasks || parsed.task || parsed.gene) return TaskRouteView.load();
  if (parsed.access) return DesktopAccessRoute.load();
  if (learnLocation(fragment)) return LearnPageRoute.load();
  if (parsed.isAdding) return AddGenomeRoute.load();
  return Promise.resolve();
}
