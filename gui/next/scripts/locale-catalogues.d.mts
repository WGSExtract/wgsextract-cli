import type { Plugin } from "vite";
import type { DevAnnotateSetupCatalogues } from "../src/dev-build-bar.ts";
import type { LocaleTable } from "../src/locale.ts";

type WatchFile = (path: string) => void;

export function loadLocaleCatalogue(locale: string, watch?: WatchFile): Promise<LocaleTable>;
export function loadDevBuildCatalogues(watch?: WatchFile): Promise<DevAnnotateSetupCatalogues>;
export function loadCatalogues(watch?: WatchFile): Promise<Record<string, LocaleTable>>;
export function localeCatalogues(): Plugin;

export type CatalogueSection = "core" | "learn" | "tasks";

export declare const CATALOGUE_SECTIONS: readonly ["core", "learn", "tasks"];

export declare function classifyCatalogueKey(key: string): CatalogueSection;
export declare function loadLocaleSection(
  locale: string,
  section: CatalogueSection,
  watch?: (path: string) => void
): Promise<Record<string, string>>;
export declare function emitCatalogueModule(table: Record<string, unknown>): string;
