import { mount } from "svelte";
import Root from "./Root.svelte";
import enCatalogue from "virtual:next-catalogue/en";
import { ensureLocaleLoaded, installCatalogues, registerCatalogueLoaders, systemLocale } from "./locale.ts";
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
if (initialLocale !== "en") {
  void ensureLocaleLoaded(initialLocale);
}
mount(Root, { target });
target.setAttribute("data-state", "ready");
