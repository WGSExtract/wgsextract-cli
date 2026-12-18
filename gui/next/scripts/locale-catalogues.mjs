import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { parse } from "smol-toml";

const id = "virtual:next-catalogues";
const localePrefix = "virtual:next-catalogue/";
// Only the dev build bar imports this module, so release bundles drop it with the bar.
const devBuildId = "virtual:next-dev-build-catalogues";
const devBuildKeyPrefix = "app.devBuild.";
const supportedLocales = new Set(["en", "de", "fr", "pt-BR"]);
const sharedKeys = new Set([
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
  "viewer.invalidLocus",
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

export async function loadCatalogues(watch = () => {}) {
  const catalogues = await Promise.all(
    [...supportedLocales].map(async (locale) => [locale, await loadLocaleCatalogue(locale, watch)])
  );
  return Object.fromEntries(catalogues);
}

export function localeCatalogues() {
  return {
    name: "next-catalogues",
    resolveId(source) {
      if (source === id || source === devBuildId) return `\0${source}`;
      if (source.startsWith(localePrefix)) {
        const locale = source.slice(localePrefix.length);
        if (supportedLocales.has(locale)) return `\0${source}`;
      }
    },
    async load(source) {
      if (source === `\0${id}`) {
        return `export default ${JSON.stringify(await loadCatalogues((path) => this.addWatchFile(path)))}`;
      }
      if (source === `\0${devBuildId}`) {
        return `export default ${JSON.stringify(await loadDevBuildCatalogues((path) => this.addWatchFile(path)))}`;
      }
      if (source.startsWith(`\0${localePrefix}`)) {
        const locale = source.slice(localePrefix.length + 1);
        if (supportedLocales.has(locale)) {
          return `export default ${JSON.stringify(await loadLocaleCatalogue(locale, (path) => this.addWatchFile(path)))}`;
        }
      }
    },
  };
}
