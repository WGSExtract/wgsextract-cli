import { createHash } from "node:crypto";
import { readdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { installCatalogues } from "../src/locale.ts";
import { installSharedTsResolver } from "./resolve-shared-ts.mjs";

const LOCALES = ["en", "de", "fr", "pt-BR"];
const CACHE_PREFIX = ".next-test-catalogues-";

function catalogueStamp() {
  const hash = createHash("sha256");
  const scriptPath = fileURLToPath(new URL("../scripts/locale-catalogues.mjs", import.meta.url));
  const scriptStat = statSync(scriptPath);
  hash.update(`script:${scriptStat.size}:${scriptStat.mtimeMs}\0`);
  for (const locale of LOCALES) {
    const filePath = fileURLToPath(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url));
    const stats = statSync(filePath);
    hash.update(`${locale}:${stats.size}:${stats.mtimeMs}\0`);
  }
  return hash.digest("hex").slice(0, 16);
}

async function loadCachedCatalogues() {
  const nodeModules = fileURLToPath(new URL("../node_modules", import.meta.url));
  let cacheFile;
  try {
    cacheFile = path.join(nodeModules, `${CACHE_PREFIX}${catalogueStamp()}.json`);
    return JSON.parse(readFileSync(cacheFile, "utf8"));
  } catch {
    // Cache miss or unavailable; fall back to parsing TOML sources.
  }
  const { loadCatalogues } = await import("../scripts/locale-catalogues.mjs");
  const catalogues = await loadCatalogues();
  if (cacheFile) {
    const tmpFile = `${cacheFile}.${process.pid}.tmp`;
    try {
      writeFileSync(tmpFile, JSON.stringify(catalogues), "utf8");
      renameSync(tmpFile, cacheFile);
      const keepName = path.basename(cacheFile);
      for (const name of readdirSync(nodeModules)) {
        if (name.startsWith(CACHE_PREFIX) && name.endsWith(".json") && name !== keepName) {
          rmSync(path.join(nodeModules, name), { force: true });
        }
      }
    } catch {
      rmSync(tmpFile, { force: true });
    }
  }
  return catalogues;
}

installSharedTsResolver();
installCatalogues(await loadCachedCatalogues());
