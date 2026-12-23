import { mount } from "svelte";
import Root from "./Root.svelte";
import { documentParsed } from "./document-parsed.ts";
import enCoreCatalogue from "virtual:next-catalogue/en/core";
import { ensureLocaleLoaded, installCatalogues, registerSectionLoaders, systemLocale } from "./locale.ts";
import { preloadRoute } from "./route-loaders.ts";
import { routeFromLocation } from "./router.ts";
import "./styles/v2-tokens.css";
import "./styles/shell.css";
import "./styles/components.css";
import "./jobs/jobs.css";
import "./styles/library-actions.css";
import "./styles/library.css";

const target = document.querySelector("#app");
if (!target) throw new Error("Missing app root");
installCatalogues({ en: enCoreCatalogue }, { section: "core" });
registerSectionLoaders({
  en: {
    learn: () => import("virtual:next-catalogue/en/learn"),
    tasks: () => import("virtual:next-catalogue/en/tasks"),
  },
  de: {
    core: () => import("virtual:next-catalogue/de/core"),
    learn: () => import("virtual:next-catalogue/de/learn"),
    tasks: () => import("virtual:next-catalogue/de/tasks"),
  },
  fr: {
    core: () => import("virtual:next-catalogue/fr/core"),
    learn: () => import("virtual:next-catalogue/fr/learn"),
    tasks: () => import("virtual:next-catalogue/fr/tasks"),
  },
  "pt-BR": {
    core: () => import("virtual:next-catalogue/pt-BR/core"),
    learn: () => import("virtual:next-catalogue/pt-BR/learn"),
    tasks: () => import("virtual:next-catalogue/pt-BR/tasks"),
  },
});
const initialLocale = systemLocale(navigator.languages);
const initialTasks: Promise<unknown>[] = [
  documentParsed()
    .then(() => preloadRoute(routeFromLocation(location.pathname, location.search)))
    .catch(() => undefined),
];
if (initialLocale !== "en") {
  initialTasks.push(ensureLocaleLoaded(initialLocale).catch(() => undefined));
}
await Promise.all(initialTasks);
mount(Root, { target });
target.setAttribute("data-state", "ready");
