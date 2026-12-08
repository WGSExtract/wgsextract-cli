import assert from "node:assert/strict";
import test from "node:test";

const { validateManifest } = await import("../dist/web/src/server/manifest-validator.js");

function validManifest() {
  return {
    id: "fixture",
    displayName: "Fixture",
    summary: "A fixture bundle.",
    setup: { steps: [{ id: "tool", kind: "setupScript", label: "Tool", value: "scripts/tool.sh" }] },
    uninstall: { steps: [] },
    exitCodeReference: [{ code: 3, title: "Missing input", summary: "An input file was not found." }],
    pages: [
      {
        id: "main",
        title: "Main",
        summary: "Main page.",
        sections: [
          {
            id: "inputs",
            controls: [{ id: "sample", label: "Sample", kind: "text" }],
            actions: [{ id: "run", title: "Run", command: { executable: "tool" } }],
          },
        ],
      },
    ],
  };
}

function rejects(mutate, pattern) {
  const manifest = validManifest();
  mutate(manifest);
  assert.throws(() => validateManifest(manifest), pattern);
}

test("manifest validator accepts a complete manifest", () => {
  assert.doesNotThrow(() => validateManifest(validManifest()));
});

test("manifest validator requires top-level identity fields", () => {
  rejects((manifest) => { delete manifest.summary; }, /Required field is empty: summary/);
  rejects((manifest) => { manifest.displayName = "  "; }, /Required field is empty: displayName/);
});

test("manifest validator requires pages with sections", () => {
  rejects((manifest) => { manifest.pages = []; }, /at least one page/);
  rejects((manifest) => { manifest.pages[0].sections = []; }, /Page 'main' must define at least one section/);
});

test("manifest validator rejects duplicate ids", () => {
  rejects((manifest) => { manifest.pages.push({ ...manifest.pages[0] }); }, /Duplicate id 'main' at pages\./);
  rejects(
    (manifest) => { manifest.pages[0].sections[0].controls.push({ id: "sample", label: "Again", kind: "text" }); },
    /Duplicate id 'sample' at pages\.main\.sections\.inputs\.controls/,
  );
  rejects((manifest) => { manifest.exitCodeReference.push({ code: "3", title: "T", summary: "S" }); }, /Duplicate id '3' at exitCodeReference/);
});

test("manifest validator checks the result document declaration", () => {
  const manifest = validManifest();
  manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], arguments: ["--json"] };
  assert.doesNotThrow(() => validateManifest(manifest));
  rejects((manifest) => { manifest.resultDocument = { format: "other/1", executables: ["tool"] }; }, /resultDocument\.format/);
  rejects((manifest) => { manifest.resultDocument = { format: "wgsextract.result/1", executables: [] }; }, /resultDocument\.executables/);
  rejects((manifest) => { manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], arguments: [1] }; }, /resultDocument\.arguments/);
  rejects((manifest) => { manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], cardArguments: "--card" }; }, /resultDocument\.cardArguments/);
});

test("manifest validator checks how an action shows its result", () => {
  const manifest = validManifest();
  Object.assign(manifest.pages[0].sections[0].actions[0], { resultCard: true, openOutput: ["multiqc_report", "fastqc_report_html"] });
  assert.doesNotThrow(() => validateManifest(manifest));
  rejects((manifest) => { manifest.pages[0].sections[0].actions[0].resultCard = "yes"; }, /resultCard/);
  rejects((manifest) => { manifest.pages[0].sections[0].actions[0].openOutput = []; }, /openOutput/);
  rejects((manifest) => { manifest.pages[0].sections[0].actions[0].openOutput = "report"; }, /openOutput/);
});

test("manifest validator checks a quiet action", () => {
  const manifest = validManifest();
  manifest.pages[0].sections[0].actions[0].quiet = true;
  assert.doesNotThrow(() => validateManifest(manifest));
  rejects((manifest) => { manifest.pages[0].sections[0].actions[0].quiet = "yes"; }, /quiet: expected true or false/);
  rejects((manifest) => {
    const action = manifest.pages[0].sections[0].actions[0];
    delete action.command;
    Object.assign(action, { quiet: true, setFields: { sample: "x" } });
  }, /quiet: only an action with a command/);
});

test("manifest validator rejects paths that escape the bundle", () => {
  rejects((manifest) => { manifest.setup.steps[0].value = "../outside.sh"; }, /Invalid relative path at setup\.steps\.tool\.value/);
  rejects((manifest) => { manifest.setup.steps[0].value = "C:\\tools\\setup.ps1"; }, /Invalid relative path/);
  rejects((manifest) => { manifest.iconPath = "/etc/icon.png"; }, /Invalid relative path at iconPath/);
  rejects(
    (manifest) => { manifest.pages[0].sections[0].dataSource = { path: "{{home}}/list.py" }; },
    /Invalid relative path at pages\.main\.sections\.inputs\.dataSource\.path/,
  );
});

test("manifest validator checks config file locations", () => {
  const configFile = (path) => (manifest) => {
    manifest.pages[0].sections[0].controls.push({ id: "config", label: "Config", kind: "configEditor", configFile: { path } });
  };
  assert.doesNotThrow(() => { const manifest = validManifest(); configFile("{{bundleWorkspace}}/config.toml")(manifest); validateManifest(manifest); });
  rejects(configFile("{{tmp}}/config.toml"), /Invalid relative path at .*configFile\.path/);
});

test("manifest validator checks actions", () => {
  rejects((manifest) => { manifest.pages[0].sections[0].actions[0].command.executable = ""; }, /Action 'run' must define a command executable/);
  rejects((manifest) => { manifest.pages[0].sections[0].actions[0].textIcon = "abc"; }, /must be 1 or 2 characters/);
  rejects((manifest) => { manifest.pages[0].sections[0].actions[0].visibleWhen = [{ placeholder: "sample" }]; }, /Required field is empty: .*visibleWhen\.0/);
  rejects((manifest) => { manifest.pages[0].sections[0].visibleWhen = [{ placeholder: "sample" }]; }, /Required field is empty: .*visibleWhen\.0/);
  rejects(
    (manifest) => { manifest.pages[0].sections[0].actions[0].confirm = { title: "Sure?", confirmButtonTitle: "Yes" }; },
    /Required field is empty: .*confirm\.cancelButtonTitle/,
  );
});

test("manifest validator checks setFields actions and the selection", () => {
  const manifest = validManifest();
  manifest.pages[0].sections[0].actions[0] = { id: "pick", title: "Pick", setFields: { sample: "{{row.id}}" }, openPage: "main" };
  manifest.selection = { field: "sample", page: "main", clearFields: ["other"] };
  assert.doesNotThrow(() => validateManifest(manifest));
  const setFields = (fields) => (m) => { m.pages[0].sections[0].actions[0] = { id: "pick", title: "Pick", setFields: fields }; };
  rejects(setFields({}), /Invalid .*setFields: expected an object/);
  rejects(setFields({ sample: 1 }), /Invalid .*setFields: expected an object/);
  rejects(setFields({ " ": "x" }), /Invalid .*setFields: expected an object/);
  rejects((m) => { m.pages[0].sections[0].actions[0].openPage = "main"; }, /only an action with setFields opens a page/);
  rejects((m) => { m.pages[0].sections[0].actions[0].setFields = { sample: "" }; }, /can define only one of command, viewerInput, checkSelection and setFields/);
  rejects((m) => { m.selection = { field: "" }; }, /Required field is empty: selection\.field/);
  rejects((m) => { m.selection = { field: "sample", page: "nowhere" }; }, /no page 'nowhere'/);
  rejects((m) => { m.selection = { field: "sample", clearFields: "other" }; }, /selection\.clearFields/);
});

test("manifest validator counts emoji text icons as single characters", () => {
  const manifest = validManifest();
  manifest.textIcon = "👩‍🔬";
  assert.doesNotThrow(() => validateManifest(manifest));
});

test("manifest validator checks setup step platforms and admin flags", () => {
  rejects((manifest) => { manifest.setup.steps[0].platforms = ["beos"]; }, /Unsupported setup platform at setup\.steps\.0\.platforms\.0: beos/);
  rejects((manifest) => { manifest.setup.steps[0].requiresAdmin = "yes"; }, /Invalid setup\.steps\.0\.requiresAdmin/);
  // A kind the setup runner can't run (and Settings can't name) fails at load, not mid-setup.
  rejects((manifest) => { manifest.setup.steps[0].kind = "setupScritp"; }, /Invalid setup\.steps\.tool\.kind: expected one of pathTool, /);
});

test("manifest validator checks control persist flag", () => {
  const manifest = validManifest();
  manifest.pages[0].sections[0].controls[0].persist = false;
  assert.doesNotThrow(() => validateManifest(manifest));
  rejects(
    (m) => { m.pages[0].sections[0].controls[0].persist = "false"; },
    /Invalid pages\.main\.sections\.inputs\.controls\.sample\.persist: expected true or false\./,
  );
});
