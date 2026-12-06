import { loadCatalogues } from "../scripts/locale-catalogues.mjs";
import { installCatalogues } from "../src/locale.ts";

installCatalogues(await loadCatalogues());
