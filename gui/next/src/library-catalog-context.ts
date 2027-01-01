import { getContext, setContext } from "svelte";
import type { GenomeFile, Person } from "./library.ts";
import type { LibrarySourceChoice } from "./components/library-source-picker.ts";
import type { Draft } from "./tools/schema.ts";

const libraryCatalogKey = Symbol("library catalog");
const taskSourceNavigationKey = Symbol("task source navigation");

export interface LibraryCatalogContext {
  people: () => readonly Person[];
  unassigned: () => readonly GenomeFile[];
  pickerScope: () => string | undefined;
  workspaceRevision: () => string | undefined;
  loading: () => boolean;
  truncated: () => boolean;
  accessOnly: () => boolean | undefined;
}

export interface PreservedToolManualDrafts {
  op: string;
  slug: string;
  drafts: Record<string, Draft>;
  mode?: string;
}

export interface TaskSourceNavigationContext {
  taskId: () => string;
  unassignedFilePath: () => string | undefined;
  selectSource: (choice: LibrarySourceChoice) => void;
  setPrimaryFormats: (formats: readonly string[] | undefined) => void;
  registerManualDrafts: (getter: (() => PreservedToolManualDrafts | undefined) | undefined) => void;
  consumeManualDrafts: (op: string, slug: string) => Pick<PreservedToolManualDrafts, "drafts" | "mode"> | undefined;
  registerSameRoutePick: (handler: ((choice: LibrarySourceChoice) => void) | undefined) => void;
}

const emptyCatalog: LibraryCatalogContext = {
  people: () => [],
  unassigned: () => [],
  pickerScope: () => undefined,
  workspaceRevision: () => undefined,
  loading: () => false,
  truncated: () => false,
  accessOnly: () => undefined,
};

export function provideLibraryCatalog(catalog: LibraryCatalogContext) {
  setContext<LibraryCatalogContext>(libraryCatalogKey, catalog);
}

export function useLibraryCatalog(): LibraryCatalogContext {
  return getContext<LibraryCatalogContext>(libraryCatalogKey) ?? emptyCatalog;
}

export function provideTaskSourceNavigation(navigation: TaskSourceNavigationContext) {
  setContext<TaskSourceNavigationContext>(taskSourceNavigationKey, navigation);
}

export function useTaskSourceNavigation(): TaskSourceNavigationContext | undefined {
  return getContext<TaskSourceNavigationContext>(taskSourceNavigationKey);
}
