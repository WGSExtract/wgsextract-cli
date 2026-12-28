import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { parse } from "smol-toml";

const id = "virtual:next-catalogues";
const localePrefix = "virtual:next-catalogue/";
// Only the dev build bar imports this module, so release bundles drop it with the bar.
const devBuildId = "virtual:next-dev-build-catalogues";
const devBuildKeyPrefix = "app.devBuild.";
const supportedLocales = new Set(["en", "de", "fr", "pt-BR"]);
export const CATALOGUE_SECTIONS = /** @type {const} */ (["core", "learn", "tasks"]);
const supportedSections = new Set(CATALOGUE_SECTIONS);
const learnRoutePrefixes = [
  "next.ui.routes.dna.",
  "next.ui.routes.sequencing.",
  "next.ui.routes.files.",
  "next.ui.routes.reference.",
  "next.ui.routes.variants.",
  "next.ui.routes.ancestry.",
  "next.ui.routes.health.",
  "next.ui.routes.privacy.",
  "next.ui.routes.index.",
  "next.ui.routes.glossary.",
  "next.ui.routes.learnPage.",
];
const coreRunKeys = new Set([
  "next.data.run.vcf-bgzf.action",
  "next.data.run.vcf-index.action",
  "next.data.run.vcf-sort.action",
  "next.data.run.info-calculate-coverage.action",
]);
const coreGuidedPrefixes = ["next.ui.guided.guidedRun.", "next.ui.guided.convertJob.", "next.ui.guided.dnaTest."];
const glossaryLabelKey = /^next\.learn\.glossary\.[\w-]+\.(?:term|short)$/;
const coreToolsPrefixes = [
  "next.ui.tools.libraryPedigree.",
  "next.ui.tools.multiSources.",
  "next.ui.tools.toolRunStrip.",
  "next.ui.tools.pathPicker.",
  "next.ui.tools.artifactReader.",
];
const sharedKeys = new Set([
  "app.bundle.stateStale",
  "app.setup.bundleChanged",
  "app.colorTheme.system",
  "app.colorTheme.light",
  "app.colorTheme.dark",
  "app.next.switchBusy",
  "app.next.switchHelp",
  "app.next.switchOnce",
  "app.next.switchSaveError",
  "app.refreshing.title",
  "language.setting.label",
  "language.setting.systemDefault",
  "viewer.ideogram",
  "viewer.invalidLocus",
  "viewer.loadFailed",
  "viewer.locus",
  "viewer.remoteConfigurationInvalid",
  "viewer.remoteConsent",
  "viewer.remoteDestination",
  "viewer.remoteForget",
  "viewer.remoteHelp",
  "viewer.remoteImport",
  "viewer.remoteIndex",
  "viewer.remoteNotConfigured",
  "viewer.remoteOpen",
  "viewer.remotePath",
  "viewer.remotePlaintext",
  "viewer.remoteReference",
  "viewer.remoteReferenceHelp",
  "viewer.remoteTitle",
  "viewer.remoteUnavailable",
  "viewer.snapshot",
]);

async function loadLocaleEntries(locale, watch) {
  const path = fileURLToPath(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url));
  watch(path);
  return Object.entries(parse(await readFile(path, "utf8")));
}

export async function loadLocaleCatalogue(locale, watch = () => {}) {
  const entries = await loadLocaleEntries(locale, watch);
  return Object.fromEntries(
    entries.filter(
      ([key]) =>
        key.startsWith("next.") ||
        key.startsWith("app.nextSetup.") ||
        key.startsWith("app.desktop.picker.") ||
        sharedKeys.has(key)
    )
  );
}

export async function loadDevBuildCatalogues(watch = () => {}) {
  const catalogues = await Promise.all(
    [...supportedLocales].map(async (locale) => {
      const entries = await loadLocaleEntries(locale, watch);
      return [locale, Object.fromEntries(entries.filter(([key]) => key.startsWith(devBuildKeyPrefix)))];
    })
  );
  return Object.fromEntries(catalogues);
}

export function classifyCatalogueKey(key) {
  if (key === "next.ui.routes.reference.genome-build") return "core";
  // TermLink renders glossary terms and their tooltip definitions outside Learn, before any route section loads.
  if (glossaryLabelKey.test(key)) return "core";
  if (key.startsWith("next.learn.glossary.") || learnRoutePrefixes.some((prefix) => key.startsWith(prefix))) {
    return "learn";
  }
  if (
    key.startsWith("next.data.recipe.") ||
    (key.startsWith("next.data.field.") && key !== "next.data.field.literal-region-help") ||
    (key.startsWith("next.data.run.") && !coreRunKeys.has(key)) ||
    (key.startsWith("next.ui.guided.") && !coreGuidedPrefixes.some((prefix) => key.startsWith(prefix))) ||
    (key.startsWith("next.ui.tools.") && !coreToolsPrefixes.some((prefix) => key.startsWith(prefix)))
  ) {
    return "tasks";
  }
  return "core";
}

export async function loadLocaleSection(locale, section, watch = () => {}) {
  const full = await loadLocaleCatalogue(locale, watch);
  return Object.fromEntries(Object.entries(full).filter(([key]) => classifyCatalogueKey(key) === section));
}

export function emitCatalogueModule(table) {
  return `export default JSON.parse(${JSON.stringify(JSON.stringify(table))});`;
}

export async function loadCatalogues(watch = () => {}) {
  const catalogues = await Promise.all(
    [...supportedLocales].map(async (locale) => [locale, await loadLocaleCatalogue(locale, watch)])
  );
  return Object.fromEntries(catalogues);
}

function parseVirtualLocaleId(raw) {
  const [locale, section, extra] = raw.split("/");
  if (extra !== undefined || !supportedLocales.has(locale)) return undefined;
  if (section === undefined) return { locale };
  if (!supportedSections.has(section)) return undefined;
  return { locale, section };
}

export function localeCatalogues() {
  return {
    name: "next-catalogues",
    resolveId(source) {
      if (source === id || source === devBuildId) return `\0${source}`;
      if (source.startsWith(localePrefix)) {
        const parsed = parseVirtualLocaleId(source.slice(localePrefix.length));
        if (parsed) return `\0${source}`;
      }
    },
    async load(source) {
      if (source === `\0${id}`) {
        return emitCatalogueModule(await loadCatalogues((path) => this.addWatchFile(path)));
      }
      if (source === `\0${devBuildId}`) {
        return `export default ${JSON.stringify(await loadDevBuildCatalogues((path) => this.addWatchFile(path)))}`;
      }
      if (source.startsWith(`\0${localePrefix}`)) {
        const parsed = parseVirtualLocaleId(source.slice(localePrefix.length + 1));
        if (parsed) {
          const watch = (path) => this.addWatchFile(path);
          const table = parsed.section
            ? await loadLocaleSection(parsed.locale, parsed.section, watch)
            : await loadLocaleCatalogue(parsed.locale, watch);
          return emitCatalogueModule(table);
        }
      }
    },
  };
}
