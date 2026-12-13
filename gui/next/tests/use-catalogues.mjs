import * as nodeModule from "node:module";
import { loadCatalogues } from "../scripts/locale-catalogues.mjs";
import { installCatalogues } from "../src/locale.ts";
import { rewriteSharedTsSpecifier } from "./resolve-shared-ts.mjs";

if (typeof nodeModule.registerHooks === "function") {
  nodeModule.registerHooks({
    resolve(specifier, context, nextResolve) {
      return nextResolve(rewriteSharedTsSpecifier(specifier, context.parentURL), context);
    },
  });
} else {
  nodeModule.register(new URL("./resolve-shared-ts.mjs", import.meta.url));
}
installCatalogues(await loadCatalogues());
