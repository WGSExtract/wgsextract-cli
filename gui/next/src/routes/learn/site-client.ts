// Browser entry for the website's Learn pages: hydrates one server-rendered island (see site-islands.ts).
// scripts/build-learn-site.mjs bundles it once per island with that island's component; the desktop app never imports it.
import { hydrate, type Component } from "svelte";
import { installCatalogues, isLocale, setLocale, snapshotCatalogues, type LocaleTable } from "../../locale.ts";
import { learnSiteKey, learnSiteLinks } from "./site-mode.ts";

export type LearnIslandData = {
  locale: string;
  strings: LocaleTable;
  props: Record<string, unknown>;
};

/** Hydrate every `[data-learn-island=name]` on the page with its inlined strings and props. */
export function hydrateLearnIsland(name: string, component: Component<Record<string, unknown>>) {
  for (const target of document.querySelectorAll<HTMLElement>(`[data-learn-island="${name}"]`)) {
    const script = target.nextElementSibling;
    if (!(script instanceof HTMLScriptElement) || script.dataset.learnIslandData !== name) continue;
    const { locale, strings, props } = JSON.parse(script.textContent ?? "") as LearnIslandData;
    if (!isLocale(locale)) continue;
    const installed = snapshotCatalogues() ?? {};
    installCatalogues({ ...installed, [locale]: { ...installed[locale], ...strings } });
    setLocale(locale);
    hydrate(component, { target, props, context: new Map([[learnSiteKey, learnSiteLinks]]) });
    target.dataset.hydrated = "";
  }
}
