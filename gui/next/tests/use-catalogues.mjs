import { createHash, randomUUID } from "node:crypto";
import { readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { installCatalogues } from "../src/locale.ts";
import { installSharedTsResolver } from "./resolve-shared-ts.mjs";

const LOCALES = ["en", "de", "fr", "pt-BR"];
const CACHE_PREFIX = ".next-test-catalogues-";

const DEFAULT_CACHE_DIR = fileURLToPath(new URL("../node_modules", import.meta.url));
const DEFAULT_SCRIPT_PATH = fileURLToPath(new URL("../scripts/locale-catalogues.mjs", import.meta.url));
const DEFAULT_LOCALE_PATHS = LOCALES.map((locale) => [
  locale,
  fileURLToPath(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url)),
]);

export function catalogueStamp({ scriptPath = DEFAULT_SCRIPT_PATH, localePaths = DEFAULT_LOCALE_PATHS } = {}) {
  const hash = createHash("sha256");
  hash.update("script\0");
  hash.update(readFileSync(scriptPath));
  hash.update("\0");
  for (const [locale, filePath] of localePaths) {
    hash.update(`${locale}\0`);
    hash.update(readFileSync(filePath));
    hash.update("\0");
  }
  return hash.digest("hex").slice(0, 16);
}

export async function loadCachedCatalogues({
  cacheDir = DEFAULT_CACHE_DIR,
  scriptPath = DEFAULT_SCRIPT_PATH,
  localePaths = DEFAULT_LOCALE_PATHS,
  load,
  writeFile = writeFileSync,
  rename = renameSync,
} = {}) {
  let cacheFile;
  try {
    cacheFile = path.join(cacheDir, `${CACHE_PREFIX}${catalogueStamp({ scriptPath, localePaths })}.json`);
    return JSON.parse(readFileSync(cacheFile, "utf8"));
  } catch {
    // Cache miss or unavailable; fall back to parsing TOML sources.
  }
  const loadFn = load ?? (await import("../scripts/locale-catalogues.mjs")).loadCatalogues;
  const catalogues = await loadFn();
  if (cacheFile) {
    const tmpFile = `${cacheFile}.${process.pid}.${randomUUID()}.tmp`;
    try {
      writeFile(tmpFile, JSON.stringify(catalogues), "utf8");
      rename(tmpFile, cacheFile);
      const keepName = path.basename(cacheFile);
      for (const name of readdirSync(cacheDir)) {
        if (name.startsWith(CACHE_PREFIX) && name.endsWith(".json") && name !== keepName) {
          rmSync(path.join(cacheDir, name), { force: true });
        }
      }
    } catch {
      try {
        rmSync(tmpFile, { force: true });
      } catch {
        // The cache is optional, including cleanup on read-only or busy directories.
      }
    }
  }
  return catalogues;
}

installSharedTsResolver();
installCatalogues(await loadCachedCatalogues());
