import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { localizationLabels, parseTomlStrings } from "../dist/shared/localization.js";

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
