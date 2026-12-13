import assert from "node:assert/strict";
import { cp, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { pathToFileURL } from "node:url";

import {
  BUNDLED_POLICY_SOURCES,
  canonicalPolicyJson,
  defaultPolicy,
  detectPolicyRegion,
  normalizePolicyLocale,
  resolveDefaultPolicy,
  resolveDefaultPolicyWithDigest,
  resolvePolicy,
} from "../dist/shared/policy.js";
import { inlineType, systemOpenable } from "../dist/shared/artifact-type.js";
import { maxClassicRecentActions, maxClassicSessionEntries } from "../dist/shared/job-history.js";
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
