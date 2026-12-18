import type { Plugin } from "vite";
import type { DevAnnotateSetupCatalogues } from "../src/dev-build-bar.ts";
import type { LocaleTable } from "../src/locale.ts";

type WatchFile = (path: string) => void;

export function loadLocaleCatalogue(locale: string, watch?: WatchFile): Promise<LocaleTable>;
export function loadDevBuildCatalogues(watch?: WatchFile): Promise<DevAnnotateSetupCatalogues>;
export function loadCatalogues(watch?: WatchFile): Promise<Record<string, LocaleTable>>;
export function localeCatalogues(): Plugin;
