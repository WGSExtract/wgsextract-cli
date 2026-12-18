import { copyFile, mkdir, readdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolveDevBuildInfo } from "./dev-build-info.mjs";
import { buildStyles } from "./web-styles.mjs";

const appRoot = fileURLToPath(new URL("..", import.meta.url));
const repoRoot = path.resolve(appRoot, "../..");
const defaultDistDir = path.join(appRoot, "dist");
const builtinStringsDir = path.join(appRoot, "..", "resources", "BuiltinStrings");
// Dev bar strings stay out of the shipped desktop catalogue; only dev banners embed them.
const devBuildKeyPrefix = "app.devBuild.";

export async function loadDevBuildCatalogues(distDir) {
  const { parseTomlStrings } = await import(pathToFileURL(path.join(distDir, "shared", "localization.js")).href);
  const catalogues = {};
  for (const name of (await readdir(builtinStringsDir)).sort()) {
    const match = /^strings\.(.+)\.toml$/.exec(name);
    if (!match) continue;
    const table = parseTomlStrings(await readFile(path.join(builtinStringsDir, name), "utf8"));
    catalogues[match[1]] = Object.fromEntries(
      Object.entries(table).filter(([key]) => key.startsWith(devBuildKeyPrefix)),
    );
  }
  return catalogues;
}

export async function writeClassicBuildBanner({
  distDir = defaultDistDir,
  env = process.env,
  cwd = repoRoot,
  runGit,
  now,
} = {}) {
  const info = resolveDevBuildInfo({
    command: "build",
    env,
    cwd,
    ...(runGit ? { runGit } : {}),
    ...(now ? { now } : {}),
  });
  const clientDir = path.join(distDir, "web", "src", "client");
  const bannerPath = path.join(clientDir, "build-banner.js");
  await mkdir(clientDir, { recursive: true });

  if (info) {
    const catalogues = await loadDevBuildCatalogues(distDir);
    const code = [
      'import { mountDevBuildBar } from "./dev-build-bar-runtime.js";',
      `const devBuildInfo = ${JSON.stringify(info)};`,
      `const devBuildCatalogues = ${JSON.stringify(catalogues)};`,
      "export function mountBuildBanner(doc, now) {",
      "  return mountDevBuildBar(devBuildInfo, devBuildCatalogues, doc, now);",
      "}",
      "",
    ].join("\n");
    await writeFile(bannerPath, code);
    return info;
  }

  await writeFile(bannerPath, "export function mountBuildBanner() {\n  return () => {};\n}\n");
  await Promise.all([
    rm(path.join(clientDir, "dev-build-bar-runtime.js"), { force: true }),
    rm(path.join(distDir, "shared", "dev-build-bar.js"), { force: true }),
  ]);
  return null;
}

export async function buildWebAssets({
  distDir = defaultDistDir,
  env = process.env,
  cwd = repoRoot,
  skipIgv = false,
  skipStyles = false,
} = {}) {
  if (!skipIgv) {
    await import("./update-igv.mjs");
  }
  if (!skipStyles) {
    buildStyles();
  }

  // dist is already a Tauri resource; new app documents must be included there, not left in the source tree.
  const target = path.join(distDir, "web");
  await mkdir(target, { recursive: true });
  for (const name of ["viewer.html", "viewer.css"]) {
    await copyFile(path.join(appRoot, "web", name), path.join(target, name));
  }

  const { isDesktopStringKey, parseTomlStrings } = await import(
    pathToFileURL(path.join(distDir, "shared", "localization.js")).href
  );
  const english = parseTomlStrings(
    await readFile(path.join(appRoot, "..", "resources", "BuiltinStrings", "strings.en.toml"), "utf8"),
  );
  const desktop = Object.fromEntries(Object.entries(english).filter(([key]) => isDesktopStringKey(key)));
  const clientDir = path.join(target, "src", "client");
  await mkdir(clientDir, { recursive: true });
  await writeFile(
    path.join(clientDir, "desktop-fallback.js"),
    `export const englishDesktopStrings = ${JSON.stringify(desktop)};\n`,
  );

  await writeClassicBuildBanner({ distDir, env, cwd });
}

function parseCliArgs(argv) {
  let distDir = defaultDistDir;
  let skipIgv = false;
  let skipStyles = false;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--dist-dir" && i + 1 < argv.length) {
      distDir = path.resolve(argv[++i]);
    } else if (arg === "--skip-igv") {
      skipIgv = true;
    } else if (arg === "--skip-styles") {
      skipStyles = true;
    }
  }
  return { distDir, skipIgv, skipStyles };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await buildWebAssets(parseCliArgs(process.argv.slice(2)));
}
