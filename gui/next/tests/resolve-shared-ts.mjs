import { existsSync } from "node:fs";
import * as nodeModule from "node:module";
import { fileURLToPath } from "node:url";

const installedKey = Symbol.for("wgse.gui.next.sharedTsResolverInstalled");

// gui/app/shared/*.ts imports siblings using .js specifiers for tsc -> dist/ ESM output.
// When gui/next unit or browser tests execute .ts sources directly via strip-types,
// map missing relative .js imports under gui/app/shared/ to their sibling .ts sources.
export function rewriteSharedTsSpecifier(specifier, parentURL) {
  if (specifier.startsWith(".") && specifier.endsWith(".js") && parentURL?.includes("/gui/app/shared/")) {
    const tsSpecifier = `${specifier.slice(0, -3)}.ts`;
    const candidate = new URL(tsSpecifier, parentURL);
    if (existsSync(fileURLToPath(candidate))) {
      return tsSpecifier;
    }
  }
  return specifier;
}

export function installSharedTsResolver() {
  if (globalThis[installedKey]) return;
  globalThis[installedKey] = true;
  if (typeof nodeModule.registerHooks === "function") {
    nodeModule.registerHooks({
      resolve(specifier, context, nextResolve) {
        return nextResolve(rewriteSharedTsSpecifier(specifier, context.parentURL), context);
      },
    });
  } else {
    nodeModule.register(new URL("./resolve-shared-ts.mjs", import.meta.url));
  }
}

export async function resolve(specifier, context, nextResolve) {
  return nextResolve(rewriteSharedTsSpecifier(specifier, context.parentURL), context);
}
