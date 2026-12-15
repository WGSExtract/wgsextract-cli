import { getContext, setContext } from "svelte";
import type { GenomeFile, Person } from "./library.ts";
import type { LibrarySourceChoice } from "./components/library-source-picker.ts";

const libraryCatalogKey = Symbol("library catalog");
const taskSourceNavigationKey = Symbol("task source navigation");

export interface LibraryCatalogContext {
  people: () => readonly Person[];
  unassigned: () => readonly GenomeFile[];
  loading: () => boolean;
}

export interface TaskSourceNavigationContext {
  taskId: () => string;
  unassignedFilePath: () => string | undefined;
  selectSource: (choice: LibrarySourceChoice) => void;
}

const emptyCatalog: LibraryCatalogContext = {
  people: () => [],
  unassigned: () => [],
  loading: () => false,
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
