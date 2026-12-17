import assert from "node:assert/strict";
import test from "node:test";
import { appDocumentTitle } from "../src/references/routes.ts";
import { searchDestinations } from "../src/search.ts";
import { DesktopResponseError, HttpStatusError } from "../src/settings/api.ts";
import {
  classifyProblemReportOpenError,
  openProblemReportDraftInBrowserTab,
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

test("validatedProblemReportDraftUrl enforces strict https://github.com origin and bug_report.yml allowlist", () => {
  const valid =
    "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&title=Bug&diagnostics=ok";
  assert.equal(validatedProblemReportDraftUrl(valid), valid);
  assert.equal(
    validatedProblemReportDraftUrl(
      "https://github.com:8443/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml"
    ),
    undefined
  );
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

test("openProblemReportDraftInBrowserTab uses genuine noopener,noreferrer and accepts null return", (t) => {
  const calls: Array<readonly [string, string, string]> = [];
  const previousWindow = globalThis.window;
  t.after(() => {
    Object.defineProperty(globalThis, "window", { value: previousWindow, configurable: true, writable: true });
  });
  Object.defineProperty(globalThis, "window", {
    value: {
      open: (url: string, target: string, features: string) => {
        calls.push([url, target, features]);
        return null;
      },
    },
    configurable: true,
    writable: true,
  });

  const draftUrl =
    "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&title=Bug&diagnostics=ok";
  assert.equal(openProblemReportDraftInBrowserTab(draftUrl), false);
  assert.deepEqual(calls, [[draftUrl, "_blank", "noopener,noreferrer"]]);
});

test("classifyProblemReportOpenError prioritizes server codes and preserves desktop_only and custom messages", () => {
  assert.deepEqual(
    classifyProblemReportOpenError(new DesktopResponseError("Blocked by Network mode", 403, "network_disallowed")),
    { kind: "network" }
  );
  assert.deepEqual(classifyProblemReportOpenError(new DesktopResponseError("Network is off", 403, "network_off")), {
    kind: "network",
  });
  assert.deepEqual(
    classifyProblemReportOpenError(
      new DesktopResponseError("This action is only available on this computer.", 403, "desktop_only")
    ),
    {
      kind: "unknown",
      detail: "This action is only available on this computer.",
      fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
    }
  );
  assert.deepEqual(
    classifyProblemReportOpenError(new DesktopResponseError("Report preview expired.", 409, "expired")),
    { kind: "expired", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL }
  );
  assert.deepEqual(classifyProblemReportOpenError(new DesktopResponseError("Draft expired.", 409, "draft_expired")), {
    kind: "expired",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  });
  assert.deepEqual(classifyProblemReportOpenError(new DesktopResponseError("No display", 500, "open_failed")), {
    kind: "host",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  });
  assert.deepEqual(
    classifyProblemReportOpenError(new DesktopResponseError("Unexpected database error", 500, "internal_error")),
    {
      kind: "unknown",
      detail: "Unexpected database error",
      fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
    }
  );
  assert.deepEqual(classifyProblemReportOpenError(new HttpStatusError(500)), {
    kind: "unknown",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  });
  assert.deepEqual(classifyProblemReportOpenError(new HttpStatusError(409)), {
    kind: "expired",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  });
});

test("appDocumentTitle uses Report issue title for the dedicated /next/report-issue route", () => {
  assert.equal(
    appDocumentTitle({
      route: "report-issue",
      viewerOpen: false,
      toolSettings: false,
      settings: false,
      reportIssue: true,
      refSection: null,
      statesRoute: false,
      jobsRoute: false,
      tasks: false,
      learn: false,
      access: null,
      adding: false,
    }),
    "Report issue · WGS Extract"
  );
});

test("searchDestinations gates Report issue on installed non-remote desktop sessions", () => {
  const demoTargets = searchDestinations([], false, false);
  assert.equal(
    demoTargets.some((entry) => entry.href === "/next/report-issue"),
    false
  );
  const desktopTargets = searchDestinations([], false, true);
  assert.equal(
    desktopTargets.some((entry) => entry.href === "/next/report-issue"),
    true
  );
});
