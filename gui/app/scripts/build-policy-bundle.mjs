#!/usr/bin/env node
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "..", "..", "..");
const defaultPolicyRoot = path.join(repoRoot, "policy");
const defaultClair3ModelsPath = path.join(repoRoot, "src/wgsextract_cli/assets/clair3/models.json");
const defaultOutPath = path.join(scriptDir, "..", "shared", "generated", "policy-bundle.ts");
const CLAIR3_RERIO_URL_MARKER = "/clair3_models_rerio_pytorch/";

function readJson(policyRoot, relPath) {
  return JSON.parse(readFileSync(path.join(policyRoot, relPath), "utf8"));
}

function readClair3RerioModels(modelsPath = defaultClair3ModelsPath) {
  const doc = JSON.parse(readFileSync(modelsPath, "utf8"));
  const models = doc && typeof doc === "object" && doc.models && typeof doc.models === "object" ? doc.models : {};
  return Object.entries(models)
    .filter(([, meta]) => meta && typeof meta.url === "string" && meta.url.includes(CLAIR3_RERIO_URL_MARKER))
    .map(([name]) => name)
    .sort();
}

export function renderPolicyBundle(policyRoot = defaultPolicyRoot, clair3ModelsPath = defaultClair3ModelsPath) {
  const schema = readJson(policyRoot, "schemas/policy.1.schema.json");
  const clair3RerioModels = readClair3RerioModels(clair3ModelsPath);
  const sources = {
    defaults: {
      clinical: readJson(policyRoot, "defaults/clinical.json"),
      licenses: readJson(policyRoot, "defaults/licenses.json"),
      network_links: readJson(policyRoot, "defaults/network_links.json"),
      protection: readJson(policyRoot, "defaults/protection.json"),
      privacy_redaction: readJson(policyRoot, "defaults/privacy_redaction.json"),
      limits: readJson(policyRoot, "defaults/limits.json"),
    },
    regions: {
      default: readJson(policyRoot, "regions/default.json"),
      US: readJson(policyRoot, "regions/US.json"),
      EU: readJson(policyRoot, "regions/EU.json"),
      GB: readJson(policyRoot, "regions/GB.json"),
    },
    locales: {
      en: readJson(policyRoot, "locales/en.json"),
      de: readJson(policyRoot, "locales/de.json"),
      fr: readJson(policyRoot, "locales/fr.json"),
      "pt-BR": readJson(policyRoot, "locales/pt-BR.json"),
    },
  };

  return [
    "// Generated from policy/. Do not edit.",
    'import type { PolicySources } from "../policy.js";',
    "",
    `export const BUNDLED_POLICY_V1_SCHEMA: Readonly<Record<string, unknown>> = ${JSON.stringify(schema)};`,
    "",
    `export const BUNDLED_POLICY_SOURCES: PolicySources = ${JSON.stringify(sources)} as unknown as PolicySources;`,
    "",
    `export const BUNDLED_CLAIR3_RERIO_MODELS: readonly string[] = ${JSON.stringify(clair3RerioModels)};`,
    "",
  ].join("\n");
}

function isMainModule() {
  return Boolean(process.argv[1]) && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
}

if (isMainModule()) {
  const checkMode = process.argv.includes("--check");
  const rendered = renderPolicyBundle(defaultPolicyRoot);
  if (checkMode) {
    const existing = readFileSync(defaultOutPath, "utf8").replace(/\r\n/g, "\n");
    if (existing !== rendered) {
      console.error("gui/app/shared/generated/policy-bundle.ts is out of sync with policy/. Run: node gui/app/scripts/build-policy-bundle.mjs");
      process.exit(1);
    }
  } else {
    mkdirSync(path.dirname(defaultOutPath), { recursive: true });
    writeFileSync(defaultOutPath, rendered, "utf8");
  }
}
