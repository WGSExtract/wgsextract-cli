import { loadCatalogues } from "../scripts/locale-catalogues.mjs";
import { installCatalogues } from "../src/locale.ts";
import { installSharedTsResolver } from "./resolve-shared-ts.mjs";

installSharedTsResolver();
installCatalogues(await loadCatalogues());
