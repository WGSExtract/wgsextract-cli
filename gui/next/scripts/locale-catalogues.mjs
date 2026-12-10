import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { parse } from "smol-toml";

const id = "virtual:next-catalogues";
const sharedKeys = new Set([
  "app.colorTheme.system",
  "app.colorTheme.light",
  "app.colorTheme.dark",
  "app.next.switchBusy",
  "app.next.switchHelp",
  "app.next.switchOnce",
  "app.next.switchSaveError",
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

export async function loadCatalogues(watch = () => {}) {
  const catalogues = await Promise.all(
    ["en", "de", "fr", "pt-BR"].map(async (locale) => {
      const path = fileURLToPath(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url));
      watch(path);
      const entries = Object.entries(parse(await readFile(path, "utf8")));
      return [
        locale,
        Object.fromEntries(
          entries.filter(
            ([key]) =>
              key.startsWith("next.") ||
              key.startsWith("app.nextSetup.") ||
              key.startsWith("app.desktop.picker.") ||
              sharedKeys.has(key)
          )
        ),
      ];
    })
  );
  return Object.fromEntries(catalogues);
}

export function localeCatalogues() {
  return {
    name: "next-catalogues",
    resolveId(source) {
      if (source === id) return `\0${id}`;
    },
    async load(source) {
      if (source !== `\0${id}`) return;
      return `export default ${JSON.stringify(await loadCatalogues((path) => this.addWatchFile(path)))}`;
    },
  };
}
