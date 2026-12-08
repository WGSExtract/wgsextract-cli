import { onMount } from "svelte";
import { desktopFetch, desktopJson } from "../desktop-api.ts";
import { isLocale, setLocale, systemLocale, type Locale } from "../locale.ts";
import { saveDesktopState } from "./api.ts";

type LanguageChoice = Locale | null;
type ManifestLanguage = {
  localizationCode?: string;
  bundleGeneration?: number;
  bundleState?: { localizationCode?: string | null };
};

export const language = $state({ choice: null as LanguageChoice, saving: false, failed: false, ready: false });
let saveChoice: ((choice: LanguageChoice) => Promise<void>) | undefined;

function applyLocale(locale: Locale) {
  setLocale(locale);
  document.documentElement.lang = locale;
}

/** Shows the browser's preferred language before the app (and its saved language choice) loads. */
export function applyBrowserLocale() {
  applyLocale(systemLocale(navigator.languages));
}

export function changeLanguage(choice: LanguageChoice) {
  return saveChoice?.(choice);
}

export function useLanguage(installed: boolean, refreshSharedLabels: () => void) {
  onMount(() => {
    const controller = new AbortController();
    let bundleGeneration: number | undefined;
    const system = () => systemLocale(navigator.languages);
    applyLocale(system());

    async function readHostLanguage() {
      try {
        const response = await desktopFetch("/api/manifest", { signal: controller.signal });
        if (!response.ok) return;
        const manifest = await desktopJson<ManifestLanguage>(response);
        if (controller.signal.aborted) return;
        if (typeof manifest.bundleGeneration === "number") bundleGeneration = manifest.bundleGeneration;
        if (!isLocale(manifest.localizationCode)) return;
        const saved = manifest.bundleState?.localizationCode;
        language.choice = isLocale(saved) ? saved : null;
        applyLocale(manifest.localizationCode);
      } catch {
        // The local browser locale still works when the desktop host is unavailable.
      }
    }

    if (installed) {
      void readHostLanguage().finally(() => {
        if (!controller.signal.aborted) language.ready = true;
      });
    } else {
      language.ready = true;
    }

    saveChoice = async (choice) => {
      if (!language.ready || language.saving || choice === language.choice) return;
      language.saving = true;
      language.failed = false;
      try {
        if (installed) {
          await saveDesktopState({ localizationCode: choice }, bundleGeneration, controller.signal);
        }
        if (controller.signal.aborted) return;
        language.choice = choice;
        applyLocale(choice ?? system());
        if (installed) refreshSharedLabels();
      } catch {
        if (!controller.signal.aborted) language.failed = true;
      } finally {
        if (!controller.signal.aborted) language.saving = false;
      }
    };

    function systemChanged() {
      if (language.choice !== null || !language.ready || language.saving) return;
      applyLocale(system());
      if (installed) refreshSharedLabels();
    }
    window.addEventListener("languagechange", systemChanged);
    return () => {
      controller.abort();
      saveChoice = undefined;
      window.removeEventListener("languagechange", systemChanged);
    };
  });
}
