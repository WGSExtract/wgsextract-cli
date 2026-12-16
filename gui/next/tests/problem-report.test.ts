import assert from "node:assert/strict";
import test from "node:test";
import { DesktopResponseError, HttpStatusError } from "../src/settings/api.ts";
import {
  classifyProblemReportOpenError,
  PROBLEM_REPORT_NEW_ISSUE_URL,
  shouldOpenDraftInBrowserTab,
  validatedProblemReportDraftUrl,
} from "../src/settings/problem-report-open.ts";

test("shouldOpenDraftInBrowserTab uses browser tab only for non-local desktop browsers (Tailscale/LAN)", () => {
  assert.equal(shouldOpenDraftInBrowserTab({ localDesktop: false, remote: false }), true);
  assert.equal(shouldOpenDraftInBrowserTab({ localDesktop: true, remote: false }), false);
  assert.equal(shouldOpenDraftInBrowserTab({ localDesktop: false, remote: true }), false);
  assert.equal(shouldOpenDraftInBrowserTab({ localDesktop: true, remote: true }), false);
});

test("validatedProblemReportDraftUrl enforces strict GitHub bug_report.yml allowlist", () => {
  const valid =
    "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&title=Bug&diagnostics=ok";
  assert.equal(validatedProblemReportDraftUrl(valid), valid);
  assert.equal(
    validatedProblemReportDraftUrl("http://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml"),
    undefined
  );
  assert.equal(
    validatedProblemReportDraftUrl("https://evil.example/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml"),
    undefined
  );
  assert.equal(
    validatedProblemReportDraftUrl("https://github.com/WGSExtract/wgsextract-cli/issues/new?template=other.yml"),
    undefined
  );
  assert.equal(
    validatedProblemReportDraftUrl(
      "https://user@github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml"
    ),
    undefined
  );
  assert.equal(
    validatedProblemReportDraftUrl(
      "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml#frag"
    ),
    undefined
  );
  assert.equal(validatedProblemReportDraftUrl(""), undefined);
  assert.equal(validatedProblemReportDraftUrl(null), undefined);
});

test("classifyProblemReportOpenError classifies network, expired, host, and unknown failures with recovery URLs", () => {
  assert.deepEqual(
    classifyProblemReportOpenError(new DesktopResponseError("Blocked by Network mode", 403, "network_disallowed")),
    { kind: "network" }
  );
  assert.deepEqual(
    classifyProblemReportOpenError(new DesktopResponseError("Report preview expired.", 409, "expired")),
    { kind: "expired", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL }
  );
  assert.deepEqual(classifyProblemReportOpenError(new DesktopResponseError("No display", 500, "open_failed")), {
    kind: "host",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  });
  assert.deepEqual(classifyProblemReportOpenError(new HttpStatusError(500)), {
    kind: "host",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  });
  assert.deepEqual(classifyProblemReportOpenError(new DesktopResponseError("Unexpected error", 502)), {
    kind: "unknown",
    detail: "Unexpected error",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  });
});
