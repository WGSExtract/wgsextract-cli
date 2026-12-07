import { mount } from "svelte";
import Root from "./Root.svelte";
import catalogues from "virtual:next-catalogues";
import { installCatalogues } from "./locale.ts";
import "./styles/base-tokens.css";
import "./styles/v2-tokens.css";
import "./styles/shell.css";
import "./styles/components.css";
import "./jobs/jobs.css";
import "./styles/library-actions.css";
import "./styles/library.css";

const target = document.querySelector("#app");
if (!target) throw new Error("Missing app root");
installCatalogues(catalogues);
mount(Root, { target });
target.setAttribute("data-state", "ready");
