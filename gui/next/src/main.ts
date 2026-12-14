import { mount } from "svelte";
import Root from "./Root.svelte";
import enCatalogue from "virtual:next-catalogue/en";
import { ensureLocaleLoaded, installCatalogues, registerCatalogueLoaders, systemLocale } from "./locale.ts";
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
installCatalogues({ en: enCatalogue });
registerCatalogueLoaders({
  de: () => import("virtual:next-catalogue/de"),
  fr: () => import("virtual:next-catalogue/fr"),
  "pt-BR": () => import("virtual:next-catalogue/pt-BR"),
});
const initialLocale = systemLocale(navigator.languages);
const initialTasks: Promise<unknown>[] = [
  preloadRoute(routeFromLocation(location.pathname, location.search)).catch(() => undefined),
];
if (initialLocale !== "en") {
  initialTasks.push(ensureLocaleLoaded(initialLocale).catch(() => undefined));
}
await Promise.all(initialTasks);
mount(Root, { target });
target.setAttribute("data-state", "ready");
