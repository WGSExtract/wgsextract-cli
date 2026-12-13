import assert from "node:assert/strict";
import { cp, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { pathToFileURL } from "node:url";

import {
  BUNDLED_POLICY_SOURCES,
  beaconSensitiveWarning,
  canonicalPolicyJson,
  canonicalResourceLicenseId,
  clinicalDisclaimer,
  cohortDisclosurePolicy,
  conversionRequiredCode,
  conversionRequiredStatus,
  cyriusLicensePolicy,
  defaultPolicy,
  destructiveDisabledCode,
  destructivePolicy,
  detectPolicyRegion,
  doradoLicensePolicy,
  effectiveCohortMinimums,
  filesystemProtectionPolicy,
  geneIobioLicensePolicy,
  healthGateConsentVersion,
  healthGateStorageKey,
  healthGateTexts,
  isDeletableOrigin,
  isHealthGateAcknowledged,
  isHealthGatedTask,
  isPgsAuthorLicense,
  isUngatedAdvancedTask,
  isYLineageCommand,
  isYLineageOperation,
  isYSexBlockingConfidence,
  labFileProtectedCode,
  labFileProtectedText,
  licensesPolicy,
  normalizeHealthGateConsentVersion,
  normalizePolicyLocale,
  onlineOnlyPolicy,
  paraphaseLicensePolicy,
  parseStoredHealthGateVersion,
  pgsCatalogPolicy,
  protectionPolicy,
  readinessTermsNotice,
  requireResourceLicense,
  resolveDefaultPolicy,
  resolveDefaultPolicyWithDigest,
  resolvePolicy,
  resourceLicense,
  resourceLicenseSummary,
  toolLicensesPolicy,
  yDnaGateModeForCommand,
  yDnaSexGatePolicy,
} from "../dist/shared/policy.js";
import { loadBundleState, saveBundleState } from "../dist/web/src/server/bundle-state.js";
import { inlineType, systemOpenable } from "../dist/shared/artifact-type.js";
import { certificationEvidenceUrl } from "../dist/shared/command-certification.js";
import {
  APP_DEVDOCS_BASE_URL,
  APP_DOCS_BASE_URL,
  CLI_DOCS_BASE_URL,
  DIAGNOSTIC_DOC,
  DOCUMENTED_WARNINGS,
  SITE_BASE_URL,
} from "../dist/shared/docs-links.js";
import { geneIobioBuild, geneIobioConsentVersion, geneIobioUrl } from "../dist/shared/gene-iobio.js";
import { maxClassicRecentActions, maxClassicSessionEntries } from "../dist/shared/job-history.js";
import {
  HIRISPLEX_CALCULATOR_URL,
  learnDocUrl,
  PROJECT_REPOSITORY_URL,
} from "../dist/shared/learn-doc-links.js";
import { lineageExternalLinks, lineageLinkUrl } from "../dist/shared/lineage-links.js";
import {
  defaultDesktopConsent,
  moreRestrictiveNetworkMode,
  networkModeRank,
  orderedNetworkModes,
  pendingEffectiveNetworkMode,
} from "../dist/shared/network-settings.js";
import { artifactFilename, artifactPolicy } from "../dist/web/src/server/artifact-stream.js";
import { MAX_REMOTE_PASSWORD_LENGTH, MIN_REMOTE_PASSWORD_LENGTH } from "../dist/web/src/server/remote-access-config.js";
import {
  isRemoteSessionAllowedRoute,
  REMOTE_SESSION_COOKIE,
  SESSION_LIFETIME_SECONDS,
} from "../dist/web/src/server/remote-access.js";
import {
  allowedPhotoMediaTypes,
  apiTokenHeader,
  contentSecurityPolicy,
  remoteAccessSuppressedError,
} from "../dist/web/src/server/request-guard.js";
import { allowedExternalUrl } from "../dist/web/src/server/routes/docs.js";
import { setupProblemReportURL } from "../dist/web/src/server/setup-problem-report.js";

test("bundled desktop policy resolves offline from staged Tauri resources outside the checkout", async (t) => {
  const tempRoot = await mkdtemp(path.join(os.tmpdir(), "wgse-tauri-policy-"));
  t.after(async () => {
    await rm(tempRoot, { recursive: true, force: true });
  });

  const tauriDir = path.resolve("web/packagers/tauri");
  const config = JSON.parse(await readFile(path.join(tauriDir, "tauri.conf.json"), "utf8"));
  assert.equal(config.bundle.resources["../../../../../policy"], "policy");
  assert.equal(config.bundle.resources["../../../dist"], "app/dist");

  for (const [source, target] of Object.entries(config.bundle.resources)) {
    if (target === "app/dist" || target === "policy") {
      await cp(path.resolve(tauriDir, source), path.join(tempRoot, target), { recursive: true });
    }
  }

  // Create a conflicting ./policy in a separate working directory outside the checkout.
  const launchDir = await mkdtemp(path.join(os.tmpdir(), "wgse-policy-cwd-"));
  t.after(async () => {
    await rm(launchDir, { recursive: true, force: true });
  });
  await cp(path.join(tempRoot, "policy"), path.join(launchDir, "policy"), { recursive: true });
  const privacyPath = path.join(launchDir, "policy", "defaults", "privacy_redaction.json");
  const conflictingPrivacy = (await readFile(privacyPath, "utf8")).replace(
    '"redact_username": true',
    '"redact_username": false',
  );
  await writeFile(privacyPath, conflictingPrivacy, "utf8");

  const stagedModule = pathToFileURL(path.join(tempRoot, "app", "dist", "shared", "policy.js")).href;
  const script = `
    import { resolveDefaultPolicyWithDigest } from ${JSON.stringify(stagedModule)};
    const resolved = await resolveDefaultPolicyWithDigest({ policyRegion: "EU", locale: "de" });
    process.stdout.write(JSON.stringify({
      region: resolved.region.region_code,
      locale: resolved.locale,
      digest: resolved.digest,
      redact_username: resolved.privacy_redaction.problem_report.redact_username,
      min_samples: resolved.protection.cohort_disclosure.min_samples,
    }));
  `;
  const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    cwd: launchDir,
    encoding: "utf8",
  });
  assert.equal(proc.status, 0, proc.stderr);

  const stagedResult = JSON.parse(proc.stdout);
  const direct = await resolveDefaultPolicyWithDigest({ policyRegion: "EU", locale: "de" });
  assert.equal(stagedResult.region, "EU");
  assert.equal(stagedResult.locale, "de");
  assert.equal(stagedResult.digest, direct.digest);
  assert.equal(stagedResult.redact_username, true);
  assert.equal(stagedResult.min_samples, 21);

  const stagedCanonical = JSON.parse(
    await readFile(path.join(tempRoot, "policy", "defaults", "privacy_redaction.json"), "utf8"),
  );
  assert.equal(stagedCanonical.problem_report.redact_username, true);
});

test("locale validation rejects path syntax and avoids prototype inheritance", () => {
  for (const malformed of [
    "../../etc/passwd",
    "..\\..\\windows\\system32",
    "en/US",
    "en.",
    ".en",
    "en..UTF-8",
    "constructor",
    "__proto__",
  ]) {
    assert.throws(() => normalizePolicyLocale(malformed), /Malformed locale tag/);
    assert.throws(() => detectPolicyRegion(malformed), /Malformed locale tag/);
  }

  // Well-formed unsupported tags (including 8-letter Object.prototype names like "toString") fall back cleanly.
  assert.equal(normalizePolicyLocale("ja_JP.UTF-8"), "en");
  assert.equal(normalizePolicyLocale("toString"), "en");
  assert.equal(normalizePolicyLocale("valueOf"), "en");
  assert.equal(detectPolicyRegion("ja_JP.UTF-8"), "default");
});

test("strict runtime validation enforces schema and sparse floor canonicalization", async () => {
  const clone = () => structuredClone(BUNDLED_POLICY_SOURCES);

  // Sparse floor normalizes all 4 fields to explicit null/values.
  const sparse = clone();
  sparse.regions.EU.cohort_disclosure_floor = { min_samples: 30 };
  const resolvedSparse = resolvePolicy(sparse, { policyRegion: "EU", locale: "de" });
  assert.equal(resolvedSparse.protection.cohort_disclosure.min_samples, 30);
  assert.ok(
    canonicalPolicyJson(resolvedSparse).includes(
      '"cohort_disclosure_floor":{"min_allele_count":null,"min_carriers":null,"min_relatedness":null,"min_samples":30}',
    ),
  );

  // Omitted required redaction flag rejected.
  const missingFlag = clone();
  delete missingFlag.defaults.privacy_redaction.problem_report.redact_username;
  assert.throws(() => resolvePolicy(missingFlag, { policyRegion: "default", locale: "en" }));

  // Missing non-disclaimer text key rejected.
  const missingText = clone();
  delete missingText.locales.en.strings["clinical.health_gate_body"];
  assert.throws(() => resolvePolicy(missingText, { policyRegion: "default", locale: "en" }));
});

test("Slice 1 GUI modules read limits and privacy-redaction rules from central policy", async () => {
  const first = defaultPolicy();
  const second = defaultPolicy();
  assert.equal(first, second);
  assert.equal(
    canonicalPolicyJson(first),
    canonicalPolicyJson(resolveDefaultPolicy({ osLocale: "en", policyRegion: "default", locale: "en" })),
  );

  const { limits, privacy_redaction: privacy, resolved_texts: texts } = first;
  assert.equal(MIN_REMOTE_PASSWORD_LENGTH, limits.auth.min_remote_password_length);
  assert.equal(MAX_REMOTE_PASSWORD_LENGTH, limits.auth.max_remote_password_length);
  assert.equal(REMOTE_SESSION_COOKIE, limits.auth.remote_session_cookie);
  assert.equal(SESSION_LIFETIME_SECONDS, limits.auth.session_lifetime_seconds);
  assert.equal(apiTokenHeader, limits.auth.api_token_header.toLowerCase());
  assert.equal(contentSecurityPolicy, limits.csp.app);
  assert.equal(artifactPolicy, limits.csp.artifact_sandbox);
  assert.deepEqual([...allowedPhotoMediaTypes].sort(), [...limits.person_photo.allowed_media_types].sort());
  assert.equal(maxClassicRecentActions, limits.jobs.classic_max_recent_actions);
  assert.equal(maxClassicSessionEntries, limits.jobs.classic_max_session_entries);

  assert.equal(
    artifactFilename("a".repeat(limits.artifacts.max_filename_chars + 25)).length,
    limits.artifacts.max_filename_chars,
  );
  assert.equal(inlineType("report.html", limits.artifacts.max_inline_bytes), "text/html; charset=utf-8");
  assert.equal(inlineType("report.html", limits.artifacts.max_inline_bytes + 1), undefined);
  for (const ext of limits.artifacts.system_openable_extra_extensions) {
    assert.equal(systemOpenable(`sample${ext}`), true);
  }

  for (const exact of privacy.remote_session.allowed_get_exact) {
    assert.equal(isRemoteSessionAllowedRoute("GET", exact), true);
  }
  for (const exact of privacy.remote_session.allowed_post_exact) {
    assert.equal(isRemoteSessionAllowedRoute("POST", exact), true);
  }
  assert.equal(isRemoteSessionAllowedRoute("DELETE", "/api/next/jobs/job-1"), false);
  const suppressed = remoteAccessSuppressedError();
  assert.equal(suppressed.code, privacy.remote_session.suppressed_code);
  assert.equal(suppressed.message, texts[privacy.remote_session.suppressed_text_key]);

  const migratedTsModules = [
    "shared/artifact-type.ts",
    "shared/job-history.ts",
    "web/src/server/artifact-stream.ts",
    "web/src/server/main.ts",
    "web/src/server/remote-access-config.ts",
    "web/src/server/remote-access.ts",
    "web/src/server/remote-viewer.ts",
    "web/src/server/request-guard.ts",
    "web/src/server/result-card.ts",
    "web/src/server/result-paths.ts",
    "web/src/server/setup-problem-report.ts",
    "web/src/server/viewer-files.ts",
    "web/src/server/viewer-genes.ts",
    "web/src/server/viewer-tabix-metadata.ts",
    "web/src/server/viewer-track-metadata.ts",
    "web/src/server/routes/job-rerun.ts",
    "web/src/server/routes/job-server.ts",
    "web/src/server/routes/next-files.ts",
    "web/src/server/routes/next-job-results.ts",
    "web/src/server/routes/next-jobs.ts",
    "web/src/server/routes/next-problem-report.ts",
    "web/src/server/routes/next-settings.ts",
    "web/src/server/routes/tool-bridge.ts",
  ];
  for (const rel of migratedTsModules) {
    const source = await readFile(path.resolve(rel), "utf8");
    assert.match(source, /import\s*\{[^}]*\bdefaultPolicy\b[^}]*\}\s*from\s*"[^"]*policy\.js"/, `${rel} must import defaultPolicy`);
  }
});

test("Slice 2 GUI modules read network links, lineage parity, and allowlists from central policy", async () => {
  const { network_links: networkLinks } = defaultPolicy();

  // Docs & Learn links (Owner-approved #6: wgse.bio only, zero wgsextract.github.io).
  assert.equal(SITE_BASE_URL, networkLinks.docs.site_base_url);
  assert.equal(CLI_DOCS_BASE_URL, networkLinks.docs.cli_docs_base_url);
  assert.equal(APP_DOCS_BASE_URL, networkLinks.docs.app_docs_base_url);
  assert.equal(APP_DEVDOCS_BASE_URL, networkLinks.docs.app_devdocs_base_url);
  assert.equal(DIAGNOSTIC_DOC, networkLinks.docs.diagnostic_doc);
  assert.deepEqual([...DOCUMENTED_WARNINGS].sort(), [...networkLinks.docs.documented_warnings].sort());

  assert.equal(PROJECT_REPOSITORY_URL, networkLinks.external_tools.project_repository_url);
  assert.equal(HIRISPLEX_CALCULATOR_URL, networkLinks.external_tools.hirisplex_calculator_url);
  assert.equal(
    learnDocUrl("https://wgse.bio/wgsextract-cli/installation.html")?.href,
    "https://wgse.bio/wgsextract-cli/installation.html",
  );
  assert.equal(learnDocUrl("https://wgsextract.github.io/wgsextract-cli/installation.html"), undefined);
  assert.equal(allowedExternalUrl("https://wgsextract.github.io/wgsextract-cli/installation.html"), undefined);

  // Command certification & gene.iobio.
  assert.equal(
    certificationEvidenceUrl("bam identify")?.href,
    `${networkLinks.external_tools.certification_base_url}#command-bam-identify`,
  );
  assert.equal(geneIobioConsentVersion, networkLinks.external_tools.gene_iobio_consent_version);
  assert.equal(geneIobioUrl, networkLinks.external_tools.gene_iobio_url);
  for (const [key, value] of Object.entries(networkLinks.external_tools.gene_iobio_builds)) {
    assert.equal(geneIobioBuild(key), value);
  }
  assert.equal(geneIobioBuild("t2t"), undefined);

  // Lineage links parity (Owner-approved #4: YFull + HRAS + FTDNA).
  assert.deepEqual(lineageExternalLinks("y", "R-M269"), [
    { id: "yfull", href: "https://www.yfull.com/tree/R-M269/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=R-M269" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/R-M269/tree" },
  ]);
  assert.deepEqual(lineageExternalLinks("mt", "H1a+152"), [
    { id: "yfull", href: "https://www.yfull.com/mtree/H1a%2B152/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152" },
    { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/H1a%2B152/tree" },
  ]);
  assert.equal(
    lineageLinkUrl("https://discover.familytreedna.com/y-dna/R-M269/tree")?.href,
    "https://discover.familytreedna.com/y-dna/R-M269/tree",
  );
  assert.equal(lineageLinkUrl("https://discover.familytreedna.com/y-dna/R-M269/tree?extra=1"), undefined);

  // Network modes & ranking.
  assert.deepEqual(orderedNetworkModes, networkLinks.network_modes.ordered_modes);
  assert.equal(defaultDesktopConsent, networkLinks.network_modes.default_desktop_consent);
  assert.equal(pendingEffectiveNetworkMode, networkLinks.network_modes.pending_effective_mode);
  assert.equal(networkModeRank("off"), 0);
  assert.equal(networkModeRank("low"), 1);
  assert.equal(networkModeRank("full"), 2);
  assert.equal(moreRestrictiveNetworkMode("full", "low"), "low");
  assert.equal(moreRestrictiveNetworkMode("low", "off"), "off");

  // Setup problem report rejects credentials/port/fragment URLs in addition to non-GitHub/http.
  for (const bad of [
    "https://user@github.com/WGSExtract/wgsextract-cli/issues/new",
    "https://github.com:8443/WGSExtract/wgsextract-cli/issues/new",
    "https://github.com/WGSExtract/wgsextract-cli/issues/new#frag",
  ]) {
    assert.equal(setupProblemReportURL({ url: bad }, { title: "t", details: "d" }), undefined, bad);
  }

  const slice2PolicyModules = [
    "shared/learn-doc-links.ts",
    "shared/lineage-links.ts",
    "shared/docs-links.ts",
    "shared/command-certification.ts",
    "shared/gene-iobio.ts",
    "shared/network-settings.ts",
  ];
  for (const rel of slice2PolicyModules) {
    const source = await readFile(path.resolve(rel), "utf8");
    assert.match(source, /import\s*\{[^}]*\bdefaultPolicy\b[^}]*\}\s*from\s*"[^"]*policy\.js"/, `${rel} must import defaultPolicy`);
  }
});

test("Slice 3 clinical disclaimers resolve across (default, US, EU, GB) and HealthGate consent_version migrates cleanly", async (t) => {
  const { clinical } = defaultPolicy();

  // Regional confidence disclaimer cascade (Owner-approved #3 & #10).
  const neutral = clinicalDisclaimer("confidence", { policyRegion: "default", locale: "en" });
  assert.doesNotMatch(neutral, /CLIA\/CAP/);
  assert.match(neutral, /accredited clinical laboratory before acting on it\./);

  const us = clinicalDisclaimer("confidence", { policyRegion: "US", locale: "en" });
  assert.match(us, /CLIA\/CAP-certified/);

  const euEn = clinicalDisclaimer("confidence", { policyRegion: "EU", locale: "en" });
  assert.match(euEn, /ISO 15189-accredited/);
  assert.doesNotMatch(euEn, /CLIA\/CAP/);

  const euDe = clinicalDisclaimer("confidence", { osLocale: "de_DE.UTF-8" });
  assert.match(euDe, /akkreditierten klinischen Labor/);
  assert.match(euDe, /ISO 15189-accredited/);

  const gb = clinicalDisclaimer("confidence", { policyRegion: "GB", locale: "en" });
  assert.match(gb, /UKAS \/ ISO 15189-accredited/);
  assert.doesNotMatch(gb, /CLIA\/CAP/);

  assert.throws(() => clinicalDisclaimer("unknown_disclaimer_id"), /Unknown clinical disclaimer/);

  // HealthGate metadata, task scoping (Owner-approved #2), and localized copy.
  assert.equal(healthGateConsentVersion(), clinical.health_gate.consent_version);
  assert.equal(healthGateStorageKey(), clinical.health_gate.storage_key);
  for (const taskId of ["personal-report", "report-changes", "medicines", "pgs"]) {
    assert.equal(isHealthGatedTask(taskId), true, `${taskId} must be gated`);
  }
  for (const taskId of ["panel-audit", "roh"]) {
    assert.equal(isHealthGatedTask(taskId), false, `${taskId} must remain ungated`);
    assert.equal(isUngatedAdvancedTask(taskId), true, `${taskId} must be listed in ungated_advanced_tasks`);
  }
  assert.match(healthGateTexts({ locale: "de" }).title, /Gesundheitsaufgaben/);

  // HealthGate consent_version parsing and re-prompt on version bump.
  assert.equal(parseStoredHealthGateVersion(null), 0);
  assert.equal(parseStoredHealthGateVersion("false"), 0);
  assert.equal(parseStoredHealthGateVersion("0"), 0);
  assert.equal(parseStoredHealthGateVersion("true"), 1);
  assert.equal(parseStoredHealthGateVersion("1"), 1);
  assert.equal(parseStoredHealthGateVersion("2"), 2);
  assert.equal(parseStoredHealthGateVersion("invalid"), 0);

  assert.equal(normalizeHealthGateConsentVersion(undefined, true), 1);
  assert.equal(normalizeHealthGateConsentVersion(undefined, false), 0);
  assert.equal(normalizeHealthGateConsentVersion(2, false), 2);

  assert.equal(isHealthGateAcknowledged(0, 1), false);
  assert.equal(isHealthGateAcknowledged(true, 1), true);
  assert.equal(isHealthGateAcknowledged(1, 1), true);
  // Bumping consent_version to 2 invalidates v1 / legacy acknowledgements so users re-confirm.
  assert.equal(isHealthGateAcknowledged(true, 2), false);
  assert.equal(isHealthGateAcknowledged(1, 2), false);
  assert.equal(isHealthGateAcknowledged(2, 2), true);

  // Desktop bundle-state migration & monotonic consent_version persistence.
  const dir = await mkdtemp(path.join(os.tmpdir(), "wgse-health-gate-state-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  await writeFile(path.join(dir, "state.json"), JSON.stringify({ healthTasksAcknowledged: true }), "utf8");
  const migrated = await loadBundleState(dir);
  assert.equal(migrated.healthTasksConsentVersion, 1);
  assert.equal(migrated.healthTasksAcknowledged, true);

  const upgraded = await saveBundleState({ healthTasksConsentVersion: 2 }, dir);
  assert.equal(upgraded.healthTasksConsentVersion, 2);
  assert.equal(upgraded.healthTasksAcknowledged, true);

  // Lower version or false cannot withdraw or downgrade a recorded consent_version.
  const preserved = await saveBundleState({ healthTasksAcknowledged: false, healthTasksConsentVersion: 0 }, dir);
  assert.equal(preserved.healthTasksConsentVersion, 2);
  assert.equal(preserved.healthTasksAcknowledged, true);
});

test("Slice 4 licence helpers expose tool gates, PGS rules, and localized audited resource summaries", () => {
  const policy = defaultPolicy();
  assert.equal(licensesPolicy(), policy.licenses);
  assert.equal(toolLicensesPolicy(), policy.licenses.tool_licenses);

  // Tool licence gates and consent version alignment.
  const dorado = doradoLicensePolicy();
  assert.equal(dorado.requires_acceptance, true);
  assert.equal(dorado.consent_version, policy.clinical.consent_versions.dorado_license);

  const para = paraphaseLicensePolicy();
  assert.equal(para.bsd_license, "BSD-3-Clause-Clear");
  assert.equal(para.pacbio_license, "PacBio Software License Agreement");
  assert.equal(para.pacbio_required_platform_tag, "PACBIO");
  assert.equal(para.pinned_bsd_version, "3.3.1");

  const cyrius = cyriusLicensePolicy();
  assert.equal(cyrius.bundle_allowed, false);
  assert.equal(cyrius.noncommercial_only, true);

  const iobio = geneIobioLicensePolicy();
  assert.equal(iobio.consent_version, geneIobioConsentVersion);
  assert.equal(iobio.not_for_clinical_use, true);

  // PGS Catalog curated scores and author-licence detection.
  assert.equal(pgsCatalogPolicy().curated_scores.bmi, "PGS005198");
  assert.equal(isPgsAuthorLicense(null), false);
  assert.equal(isPgsAuthorLicense("CC-BY-4.0"), false);
  assert.equal(isPgsAuthorLicense("Creative Commons Attribution 4.0 International (CC BY 4.0)."), false);
  assert.equal(
    isPgsAuthorLicense(
      "PGS obtained from the Catalog should be cited appropriately, and used in accordance with any licensing restrictions set by the authors.",
    ),
    false,
  );
  assert.equal(isPgsAuthorLicense("Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0)."), true);
  assert.equal(isPgsAuthorLicense("Freely available to the academic community for research use."), true);

  // Resource aliases and unknown fail-closed behavior.
  assert.equal(canonicalResourceLicenseId("gene-map"), "gene_map");
  assert.equal(canonicalResourceLicenseId("microarray-targets"), "microarray");
  assert.deepEqual(resourceLicense("gene-map"), requireResourceLicense("gene_map"));
  assert.equal(resourceLicense("does-not-exist"), undefined);
  assert.throws(() => requireResourceLicense("does-not-exist"), /Unknown resource license/);
  assert.throws(() => resourceLicenseSummary("does-not-exist"), /Unknown resource license/);

  // Owner-approved #5: ancestry summary preserves derived-component caveat across all 4 locales.
  const ancestryChecks = [
    ["en", /terms for all derived components unspecified/i, /free for any use/i],
    ["de", /abgeleiteten Komponenten nicht angegeben/i, /frei für jede Verwendung/i],
    ["fr", /composants dérivés/i, /libre pour tout usage/i],
    ["pt-BR", /componentes derivados/i, /livre para qualquer uso/i],
  ];
  for (const [locale, expectedRe, forbiddenRe] of ancestryChecks) {
    const summary = resourceLicenseSummary("ancestry", { locale });
    assert.match(summary, expectedRe, `ancestry (${locale})`);
    assert.doesNotMatch(summary, forbiddenRe, `ancestry (${locale})`);
    assert.ok(readinessTermsNotice({ locale }).length > 0, `readiness notice (${locale})`);
  }
});

test("Slice 5 protection helpers expose destructive, Y-DNA sex-gate, and cohort disclosure rules", () => {
  const policy = defaultPolicy();
  assert.equal(protectionPolicy(), policy.protection);
  assert.equal(destructivePolicy(), policy.protection.destructive);
  assert.equal(onlineOnlyPolicy(), policy.protection.online_only);
  assert.equal(filesystemProtectionPolicy(), policy.protection.filesystem);
  assert.equal(yDnaSexGatePolicy(), policy.protection.y_dna_sex_gate);

  // Destructive & lab-original protection.
  assert.equal(destructivePolicy().default_allow_destructive, false);
  assert.equal(destructivePolicy().default_allow_removals, false);
  assert.equal(destructivePolicy().forbid_destructive_one_click_rerun, true);
  assert.equal(destructiveDisabledCode(), "destructive");
  assert.equal(labFileProtectedCode(), "lab_file_protected");
  assert.equal(conversionRequiredCode(), "conversion_required");
  assert.equal(conversionRequiredStatus(), "equivalent");
  assert.equal(isDeletableOrigin("generated"), true);
  for (const protectedOrigin of ["lab", "original", "", null, undefined]) {
    assert.equal(isDeletableOrigin(protectedOrigin), false);
  }
  for (const locale of ["en", "de", "fr", "pt-BR"]) {
    assert.ok(labFileProtectedText({ locale }).length > 0, `lab_file_protected (${locale})`);
    assert.ok(beaconSensitiveWarning({ locale }).length > 0, `beacon warning (${locale})`);
  }

  // Owner-approved #7: Y-DNA sex-gate asymmetry (block_unless_forced vs warn_only).
  for (const cmd of ["lineage y", "lineage y-str", "lineage y-private"]) {
    assert.equal(isYLineageCommand(cmd), true);
    assert.equal(yDnaGateModeForCommand(cmd), "block_unless_forced");
  }
  for (const op of ["lineage/y", "lineage/y-str", "lineage/y-private"]) {
    assert.equal(isYLineageOperation(op), true);
  }
  assert.equal(isYLineageOperation("lineage/mt"), false);
  for (const target of ["y", "ymt", "Y", "YMT", undefined]) {
    assert.equal(yDnaGateModeForCommand("extract", target), "warn_only");
  }
  assert.equal(yDnaGateModeForCommand("extract", "mt"), "none");
  assert.equal(isYSexBlockingConfidence("high", false), true);
  assert.equal(isYSexBlockingConfidence("medium", false), true);
  assert.equal(isYSexBlockingConfidence("low", true), true);
  assert.equal(isYSexBlockingConfidence("low", false), false);

  // Owner-approved #8: cohort disclosure defaults + regional floor clamping.
  const cd = cohortDisclosurePolicy();
  assert.deepEqual(
    {
      min_samples: cd.min_samples,
      min_allele_count: cd.min_allele_count,
      min_carriers: cd.min_carriers,
      min_relatedness: cd.min_relatedness,
    },
    { min_samples: 21, min_allele_count: 10, min_carriers: 10, min_relatedness: 0.09 },
  );
  assert.deepEqual(
    effectiveCohortMinimums({ min_samples: 4, min_allele_count: 2, min_carriers: 2, min_relatedness: 0.05 }),
    { min_samples: 4, min_allele_count: 2, min_carriers: 2, min_relatedness: 0.05 },
  );

  // Custom regional overlay with stricter floor clamps defaults and lower overrides.
  const customSources = structuredClone(BUNDLED_POLICY_SOURCES);
  customSources.regions.EU = {
    ...customSources.regions.EU,
    cohort_disclosure_floor: {
      min_samples: 30,
      min_allele_count: 15,
      min_carriers: 12,
      min_relatedness: 0.12,
    },
  };
  const euPolicy = resolvePolicy(customSources, { osLocale: "de-DE", policyRegion: "EU", locale: "en" });
  assert.equal(euPolicy.protection.cohort_disclosure.min_samples, 30);
  assert.deepEqual(
    effectiveCohortMinimums(
      { min_samples: 5, min_allele_count: 3, min_carriers: 4, min_relatedness: 0.05 },
      euPolicy,
    ),
    { min_samples: 30, min_allele_count: 15, min_carriers: 12, min_relatedness: 0.12 },
  );
  assert.equal(effectiveCohortMinimums({ min_samples: 50 }, euPolicy).min_samples, 50);
});
