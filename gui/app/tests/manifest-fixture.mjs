import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import { parseJsonWithComments } from "../dist/shared/json-comments.js";
import { localizationLabels, localizeManifest, parseTomlStrings } from "../dist/shared/localization.js";
import { allControls, configEditorControls, persistsFieldValue } from "../dist/shared/rendering.js";

const defaultExitCodeReference = [
  { code: 0, title: "Success", summary: "Command succeeded.", severity: "info" },
  { code: 2, title: "Usage error", summary: "Invalid or missing command arguments.", severity: "error" },
  { code: 126, title: "Not executable", summary: "Command could not be executed.", severity: "error" },
  { code: 127, title: "Command not found", summary: "Executable was not found.", severity: "error" },
  { code: 130, title: "Cancelled", summary: "Command was interrupted.", severity: "warning" },
];

/**
 * Loads manifest.json (with JSONC comments and pages/*.json) directly for
 * Classic client & bundle conformance tests without needing a Node server.
 */
export async function loadManifestFromRoot(bundleRoot) {
  const manifest = parseJsonWithComments(await readFile(path.join(bundleRoot, "manifest.json"), "utf8"));
  if (Array.isArray(manifest.pages) && manifest.pages.every((entry) => typeof entry === "string")) {
    manifest.pages = await Promise.all(
      manifest.pages.map(async (file) =>
        parseJsonWithComments(await readFile(path.join(bundleRoot, "pages", file), "utf8"))
      )
    );
  }
  await Promise.all((manifest.setup?.steps ?? []).map(async (step) => {
    if (step.toolVersionFile && !step.toolVersion) {
      try {
        const version = (await readFile(path.join(bundleRoot, step.toolVersionFile), "utf8")).trim();
        if (version) step.toolVersion = version;
      } catch {
        // Optional version file.
      }
    }
  }));
  const existingCodes = new Set((manifest.exitCodeReference ?? []).map((entry) => entry.code));
  manifest.exitCodeReference = [
    ...(manifest.exitCodeReference ?? []),
    ...defaultExitCodeReference.filter((entry) => !existingCodes.has(entry.code)),
  ];
  return manifest;
}

const parsedTomlCache = new Map();

async function readOptionalStrings(filePath) {
  try {
    const info = await stat(filePath);
    const stamp = `${info.mtimeMs}:${info.size}`;
    const cached = parsedTomlCache.get(filePath);
    if (cached && cached.stamp === stamp) {
      return cached.table;
    }
    const table = parseTomlStrings(await readFile(filePath, "utf8"));
    parsedTomlCache.set(filePath, { stamp, table });
    return table;
  } catch {
    return {};
  }
}

export async function loadLocalizedBundleFixture(locale, repoRoot, bundleRoot) {
  const rawManifest = await loadManifestFromRoot(bundleRoot);
  const defaultCode = rawManifest.defaultLocalizationCode ?? "en";
  const builtinDir = path.join(repoRoot, "resources", "BuiltinStrings");
  const [builtinBase, builtinOverlay, bundleBase, bundleOverlay] = await Promise.all([
    readOptionalStrings(path.join(builtinDir, `strings.${defaultCode}.toml`)),
    locale === defaultCode
      ? {}
      : readOptionalStrings(path.join(builtinDir, `strings.${locale}.toml`)),
    readOptionalStrings(path.join(bundleRoot, "strings", `strings.${defaultCode}.toml`)),
    locale === defaultCode
      ? {}
      : readOptionalStrings(path.join(bundleRoot, "strings", `strings.${locale}.toml`)),
  ]);
  const merged = { ...builtinBase, ...builtinOverlay, ...bundleBase, ...bundleOverlay };
  const manifest = localizeManifest(rawManifest, merged);
  const configValues = Object.fromEntries(
    configEditorControls(manifest).flatMap((control) =>
      (control.settings ?? []).map((setting) => [`${control.id}.${setting.id}`, setting.value ?? ""])
    )
  );
  const fieldValues = Object.fromEntries(
    allControls(manifest)
      .filter((control) => persistsFieldValue(control.kind))
      .map((control) => [control.id, control.value ?? ""])
  );
  return {
    manifest,
    labels: localizationLabels(merged),
    localizationCode: locale,
    bundleRootPath: bundleRoot,
    fieldValues,
    configValues,
  };
}
