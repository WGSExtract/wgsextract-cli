import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { localizationLabels, parseTomlStrings } from "../dist/shared/localization.js";
import { setupProblemReportURL } from "../dist/web/src/server/setup-problem-report.js";

// Report a Problem runs the CLI that setup installs, so it stayed unavailable until setup had succeeded: a user whose
// setup failed could not report the failure. The Setup section offers its own report until then.

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = Object.assign(new EventTarget(), { innerHeight: 900, setTimeout, clearTimeout });

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { canReportSetupProblem, setupProblem } = await import("../dist/web/src/client/setup-report.js");
const { renderSetupStatusSection } = await import("../dist/web/src/client/view/settings.js");
const english = parseTomlStrings(await readFile(new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url), "utf8"));
const wgsextractManifest = JSON.parse((await readFile(new URL("../../examples/WGSExtract/manifest.json", import.meta.url), "utf8"))
  .replace(/^\s*\/\/.*$/gm, ""));

const problemReport = { url: "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&labels=bug", field: "diagnostics" };

function resetState(setupRun) {
  Object.assign(state, createInitialState(), {
    labels: localizationLabels(english),
    networkSettings: { consent: "accepted", allowUpdateChecks: true, mode: "automatic", detectedCost: "unconstrained" },
    manifest: {
      pages: [],
      setup: {
        problemReport,
        steps: [
          { id: "pixi", kind: "setupScript", label: "Check for Pixi", value: "check.sh" },
          { id: "install", kind: "setupScript", label: "Install or update WGS Extract CLI", value: "setup.sh" },
        ],
      },
    },
    setupRun,
  });
}

test("Report a Problem is in the Setup section before setup has run and after it failed", () => {
  resetState(undefined);
  assert.equal(canReportSetupProblem(), true);
  assert.match(renderSetupStatusSection(), new RegExp(`data-report-setup-problem[^>]*>.*${english["app.desktop.setupReport.title"]}</button>`));

  resetState({ status: "failed", results: [] });
  assert.equal(canReportSetupProblem(), true);

  for (const status of ["ok", "warning", "running"]) {
    resetState({ status, results: [] });
    assert.equal(canReportSetupProblem(), false, status);
    assert.doesNotMatch(renderSetupStatusSection(), /data-report-setup-problem/, status);
  }

  resetState(undefined);
  delete state.manifest.setup.problemReport;
  assert.equal(canReportSetupProblem(), false, "a bundle with nowhere to report offers nothing");
});

test("the WGS Extract bundle reports setup problems to the CLI's bug report form", () => {
  assert.deepEqual(wgsextractManifest.setup.problemReport, problemReport);
});

test("the setup report names the failed step and ends with its output", () => {
  const output = Array.from({ length: 100 }, (_, index) => `line ${index}`).join("\n");
  resetState({
    status: "failed",
    error: "Setup step failed",
    results: [
      { id: "pixi", status: "ok", stdout: "pixi 0.40" },
      { id: "install", status: "failed", exitCode: 1, stdout: output, stderr: "Cannot lock WGS Extract CLI setup" },
    ],
  });

  const { title, details } = setupProblem();

  assert.equal(title, "Setup failed: Install or update WGS Extract CLI");
  assert.match(details, /Setup status: failed\nError: Setup step failed/);
  assert.match(details, /Install or update WGS Extract CLI: failed \(exit 1\)/);
  assert.match(details, /line 99\nCannot lock WGS Extract CLI setup\n```/);
  assert.doesNotMatch(details, /line 10\n/, "only the end of long output");
  assert.doesNotMatch(details, /pixi 0\.40/, "output of steps that worked is left out");

  resetState(undefined);
  assert.deepEqual(setupProblem(), { title: "Setup problem", details: "Setup status: not run" });
});

test("the report link fills the bug form, removes the home folder and user name, and fits in a link", () => {
  const environment = { appVersion: "0.14.0", bundleVersion: "0.14.0", platform: "Windows_NT 10.0.26100 x64", home: "C:\\Users\\Jane", user: "Jane" };
  const details = `Cannot lock C:\\Users\\Jane\\AppData\\Local\\WGSExtract-gui\\runtime\nc:/users/jane/x\nowner JANE, Janet stays\n${"x".repeat(20_000)}\nlast line`;

  const url = new URL(setupProblemReportURL(problemReport, { title: "Setup failed: Install", details }, environment));

  assert.equal(`${url.origin}${url.pathname}`, "https://github.com/WGSExtract/wgsextract-cli/issues/new");
  assert.equal(url.searchParams.get("template"), "bug_report.yml");
  assert.equal(url.searchParams.get("labels"), "bug");
  assert.equal(url.searchParams.get("title"), "Setup failed: Install");
  const report = url.searchParams.get("diagnostics");
  assert.match(report, /^App version: 0\.14\.0\nBundle version: 0\.14\.0\nSystem: Windows_NT 10\.0\.26100 x64\n/);
  assert.match(report, /Cannot lock ~\\AppData\\Local\\WGSExtract-gui\\runtime\n~\/x\nowner <user>, Janet stays/);
  assert.doesNotMatch(report, /Jane\b/i);
  assert.match(report, /\[\.\.\. trimmed \.\.\.\][\s\S]*last line$/);
  assert.ok(url.href.length <= 8000, String(url.href.length));
});

test("the report goes only to a GitHub new-issue form", () => {
  const problem = { title: "Setup failed", details: "" };
  for (const url of ["https://example.com/o/r/issues/new", "http://github.com/o/r/issues/new", "https://github.com/o/r/pulls", "not a url"]) {
    assert.equal(setupProblemReportURL({ url }, problem), undefined, url);
  }
  assert.equal(setupProblemReportURL(undefined, problem), undefined);
  assert.equal(new URL(setupProblemReportURL({ url: "https://github.com/o/r/issues/new" }, problem)).searchParams.has("body"), true);
});
