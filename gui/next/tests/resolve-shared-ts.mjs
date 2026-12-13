import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";

// gui/app/shared/*.ts imports siblings using .js specifiers for tsc -> dist/ ESM output.
// When gui/next unit tests execute .ts sources directly via --experimental-strip-types,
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

export async function resolve(specifier, context, nextResolve) {
  return nextResolve(rewriteSharedTsSpecifier(specifier, context.parentURL), context);
}
