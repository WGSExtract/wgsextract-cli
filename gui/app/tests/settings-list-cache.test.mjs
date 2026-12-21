import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

globalThis.localStorage = { getItem() { return null; }, setItem() {} };
globalThis.Element = class {};
globalThis.HTMLInputElement = class {};
globalThis.window = { innerHeight: 900 };
globalThis.document = { querySelector() { return null; }, querySelectorAll() { return []; } };
const { state, createInitialState } = await import("../dist/web/src/client/state.js");
const { configSettingChanged } = await import("../dist/web/src/client/operations-config.js");
const { clearDataSourceCache, ensureDataSource } = await import("../dist/web/src/client/operations-data.js");
const { bindFieldEvents } = await import("../dist/web/src/client/field-events.js");
const { renderSettingsStorageSection } = await import("../dist/web/src/client/view/settings.js");
const pages = ["tools", "library", "reference-genomes", "extract", "datasets", "settings"].map((name) =>
  JSON.parse(readFileSync(new URL(`../../examples/WGSExtract/pages/${name}.json`, import.meta.url), "utf8")));
const settings = pages.at(-1).sections.flatMap((s) => s.controls ?? []).find((c) => c.id === "wgs_settings");
const lists = pages.flatMap((p) => p.sections.flatMap((s) => (s.controls ?? []).filter((c) => ["libraryList", "checkboxMatrix"].includes(c.kind) && c.dataSource)));

function reset(t) {
  Object.assign(state, createInitialState(), { manifest: { pages: structuredClone(pages) }, uiMode: "advanced" });
  clearDataSourceCache();
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    requests.push(url);
    return Response.json(url === "/api/storage/summary" ? { totalBytes: 1024 } : { path: "/workspace/config.toml", values: {} });
  });
  for (const c of lists) state.dataSourcePayloads.set(`control:${c.id}`, { rows: [{ id: "original" }] });
  state.storageSummary = { totalBytes: 1024 };
  return requests;
}

for (const key of ["atomic_outputs", "keep_awake", "allow_reference_downloads"]) {
  test(`#2914 settings cache: ${key} preserves inventories and storage through the delegated change`, async (t) => {
    reset(t);
    let change;
    const root = { addEventListener(type, fn) { if (type === "change") change = fn; }, contains() { return true; } };
    class Input {
      dataset = { configControl: settings.id, configSetting: key, toggle: "" };
      checked = true;
      closest(selector) { return selector === "[inert]" ? null : this; }
      matches(selector) { return selector === "[data-config-control][data-config-setting]"; }
    }
    t.mock.property(globalThis, "Element", Input);
    t.mock.property(globalThis, "HTMLInputElement", Input);
    bindFieldEvents(root);
    change({ target: new Input() });
    // The event delegate deliberately returns void; drain its save and render microtasks.
    await new Promise(setImmediate);
    assert.deepEqual([...state.dataSourcePayloads.keys()].sort(), ["tools", "reference_data", "reference_genomes", "vcf_callers", "mygenomes_entries"].map((id) => `control:${id}`).sort());
    assert.deepEqual(state.storageSummary, { totalBytes: 1024 });
    for (const value of state.dataSourcePayloads.values()) assert.equal(value.rows[0].id, "original");
  });
}

test("#2914 settings cache: explicit refresh still requests list and storage", async (t) => {
  const requests = reset(t);
  const setting = settings.settings.find((s) => s.key === "keep_awake");
  await configSettingChanged("true", setting, settings);
  state.storageSummaryRequested = true; // Storage was explicitly requested before Reload.
  let click;
  const root = { addEventListener(type, fn) { if (type === "click") click = fn; }, contains() { return true; } };
  class ReloadButton {
    dataset = { loadConfig: settings.id };
    closest(selector) { return selector === "[inert]" ? null : this; }
    matches(selector) { return selector === "[data-load-config]"; }
  }
  t.mock.property(globalThis, "Element", ReloadButton);
  bindFieldEvents(root);
  click({ target: new ReloadButton() });
  await new Promise(setImmediate);
  assert.equal(requests.filter((url) => url === "/api/config/load").length, 1);
  assert.equal(state.dataSourcePayloads.size, 0);
  assert.equal(state.storageSummary, null);
  ensureDataSource("control:tools", { pageID: "tools", controlID: "tools" }, {});
  renderSettingsStorageSection();
  await new Promise(setImmediate);
  assert.equal(requests.filter((url) => url === "/api/datasource").length, 1);
  assert.equal(requests.filter((url) => url === "/api/storage/summary").length, 1);
});

for (const setting of [...settings.settings.filter((s) => s.kind === "path"), { id: "custom", key: "custom", kind: "toggle" }]) {
  test(`#2914 settings cache: ${setting.key} invalidates implicit CLI dependencies and storage`, async (t) => {
    reset(t);
    await configSettingChanged("new-value", setting, settings);
    assert.equal(state.dataSourcePayloads.size, 0);
    assert.equal(state.storageSummary, null);
  });
}

test("#2914 settings cache: explicit setting aliases and custom commands still invalidate", async (t) => {
  reset(t);
  const controls = state.manifest.pages[0].sections[0].controls;
  controls[0].dataSource.optionalArguments = [["{{ config.keep_awake }}"]];
  const custom = { id: "custom", kind: "libraryList", dataSource: { path: "custom.sh" } };
  controls.push(custom);
  state.dataSourcePayloads.set("control:custom", {});
  await configSettingChanged("true", { id: "awake", key: "keep_awake", kind: "toggle" }, settings);
  assert.equal(state.dataSourcePayloads.has("control:tools"), false);
  assert.equal(state.dataSourcePayloads.has("control:custom"), false);
  assert.equal(state.dataSourcePayloads.has("control:reference_genomes"), true);
});

for (const placeholder of ["{{wgs_settings.keep_awake}}", "{{ config.wgs_settings.keep_awake }}"]) {
  test(`#2914 settings cache: qualified placeholder ${placeholder} drops a cached result`, async (t) => {
    reset(t);
    state.manifest.pages[0].sections[0].controls[0].dataSource.optionalArguments = [[placeholder]];
    await configSettingChanged("true", settings.settings.find((s) => s.id === "keep_awake"), settings);
    assert.equal(state.dataSourcePayloads.has("control:tools"), false);
    assert.equal(state.dataSourcePayloads.has("control:reference_genomes"), true);
  });
}

test("#2914 settings cache: qualified setting edit prevents an in-flight list from restoring stale values", async (t) => {
  reset(t);
  state.manifest.pages[0].sections[0].controls[0].dataSource.optionalArguments = [["{{config.wgs_settings.keep_awake}}"]];
  state.dataSourcePayloads.delete("control:tools");
  const pending = Promise.withResolvers();
  t.mock.method(globalThis, "fetch", async (url) => url === "/api/datasource" ? pending.promise : Response.json({ path: "/workspace/config.toml" }));
  ensureDataSource("control:tools", { pageID: "tools", controlID: "tools" }, {});
  await configSettingChanged("true", settings.settings.find((s) => s.id === "keep_awake"), settings);
  assert.equal(state.loadingDataSources.has("control:tools"), false);
  pending.resolve(Response.json({ rows: [{ id: "stale" }] }));
  await new Promise(setImmediate);
  assert.equal(state.dataSourcePayloads.has("control:tools"), false);
});
