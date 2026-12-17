export type CatalogueSection = "core" | "learn" | "tasks";

export declare const CATALOGUE_SECTIONS: readonly ["core", "learn", "tasks"];

export declare function classifyCatalogueKey(key: string): CatalogueSection;
export declare function loadLocaleCatalogue(
  locale: string,
  watch?: (path: string) => void
): Promise<Record<string, string>>;
export declare function loadLocaleSection(
  locale: string,
  section: CatalogueSection,
  watch?: (path: string) => void
): Promise<Record<string, string>>;
export declare function emitCatalogueModule(table: Record<string, unknown>): string;
export declare function loadCatalogues(watch?: (path: string) => void): Promise<Record<string, Record<string, string>>>;
