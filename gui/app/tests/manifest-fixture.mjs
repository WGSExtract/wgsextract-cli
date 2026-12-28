import { readFile } from "node:fs/promises";
import path from "node:path";
import { parseJsonWithComments } from "../dist/shared/json-comments.js";
import { localizationLabels, localizeManifest, parseTomlStrings } from "../dist/shared/localization.js";
import { allControls, configEditorControls, persistsFieldValue } from "../dist/shared/rendering.js";

// Fallbacks from daemon/internal/server/classic_localization.go:effectiveExitCodeReference.
const defaultExitCodeReference = [
  { code: 1, title: "General command failure", summary: "The command reported a generic failure. Review the output for details.", severity: "error" },
  { code: 2, title: "Command-line usage error", summary: "The command arguments were not accepted. Check required inputs, paths, and selected options before running again.", severity: "error" },
  { code: 126, title: "Command found but not executable", summary: "The command or script exists but could not be executed. Check file permissions and whether setup completed successfully.", severity: "error" },
  { code: 127, title: "Command not found", summary: "The command runner could not find the executable. Run setup for this bundle and verify the runtime workspace exists.", severity: "error" },
  { code: 130, title: "Command cancelled", summary: "The command was interrupted by the user. Any partial output or temporary files may need to be cleaned up before retrying.", severity: "warning" },
];

/**
 * Loads manifest.json (with JSONC comments and pages/*.json) directly for
 * Classic client & bundle conformance tests without needing a Node server.
 */
export async function loadManifestFromRoot(bundleRoot) {
  const manifest = parseJsonWithComments(await readFile(path.join(bundleRoot, "manifest.json"), "utf8"));
  if (Array.isArray(manifest.pages) && manifest.pages.every((entry) => typeof entry === "string")) {
    manifest.pages = await Promise.all(
      manifest.pages.map(async (file) => {
        const page = parseJsonWithComments(await readFile(path.join(bundleRoot, "pages", file), "utf8"));
        await expandSectionIncludes(bundleRoot, page);
        return page;
      })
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
  ].sort((a, b) => a.code - b.code);
  return manifest;
}

async function expandSectionIncludes(bundleRoot, page) {
  if (!Array.isArray(page?.sections)) return;
  const expanded = [];
  for (const item of page.sections) {
    if (item && typeof item === "object" && typeof item.sectionInclude === "string") {
      let raw = await readFile(path.join(bundleRoot, "sections", item.sectionInclude), "utf8");
      const params = item.includeParams && typeof item.includeParams === "object" ? item.includeParams : {};
      for (const [key, value] of Object.entries(params)) {
        raw = raw.replaceAll(`{{@${key}}}`, String(value));
      }
      const sections = parseJsonWithComments(raw);
      const list = Array.isArray(sections) ? sections : [sections];
      if (Array.isArray(item.parentControls) && item.parentControls.length && list.length && list[0] && typeof list[0] === "object") {
        list[0].controls = [...(Array.isArray(list[0].controls) ? list[0].controls : []), ...item.parentControls];
      }
      expanded.push(...list);
    } else {
      expanded.push(item);
    }
  }
  page.sections = expanded;
}

const parsedTomlCache = new Map();

async function readOptionalStrings(filePath) {
  try {
    const raw = await readFile(filePath, "utf8");
    const cached = parsedTomlCache.get(filePath);
    if (cached && cached.raw === raw) {
      return cached.table;
    }
    const table = parseTomlStrings(raw);
    parsedTomlCache.set(filePath, { raw, table });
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
  rawManifest.exitCodeReference = rawManifest.exitCodeReference.map((entry) => defaultExitCodeReference.includes(entry) ? {
    ...entry,
    title: merged[`exitCodes.default.${entry.code}.title`] ?? entry.title,
    summary: merged[`exitCodes.default.${entry.code}.summary`] ?? entry.summary,
  } : entry);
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
