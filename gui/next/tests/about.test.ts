import assert from "node:assert/strict";
import test from "node:test";
import {
  aboutProductVersion,
  aboutVersionRows,
  aboutVersions,
  formatAppVersion,
  formatVersionsForCopy,
  PROJECT_REPOSITORY_URL,
} from "../src/about.ts";
import { activeLocale, setLocale } from "../src/locale.ts";
import type { DesktopSettings } from "../src/settings/api.ts";

test("#2204: About exposes the canonical project repository URL", () => {
  assert.equal(PROJECT_REPOSITORY_URL, "https://github.com/WGSExtract/wgsextract-cli");
});

test("#2907: About uses the release version and shows only known component versions", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");
  const all = { appVersion: " 0.17.1 ", bundleVersion: "0.17.2", daemonVersion: "abc123", cliVersion: "0.17.3" };
  assert.equal(aboutProductVersion(all), "WGS Extract 0.17.2");
  assert.deepEqual(aboutVersionRows(all), [
    { id: "app", label: "Desktop app", value: "0.17.1" },
    { id: "daemon", label: "Background service", value: "abc123" },
    { id: "cli", label: "Command line", value: "0.17.3" },
  ]);
  for (const [key, id] of [
    ["appVersion", "app"],
    ["daemonVersion", "daemon"],
    ["cliVersion", "cli"],
  ] as const) {
    for (const value of [undefined, "", " "]) {
      const missing = { ...all, [key]: value };
      assert.deepEqual(
        aboutVersionRows(missing),
        aboutVersionRows(all).filter((row) => row.id !== id)
      );
      assert.ok(!formatVersionsForCopy(missing).includes("unknown"));
    }
  }
  assert.deepEqual(aboutVersionRows({}), []);
  assert.equal(aboutProductVersion({}), "WGS Extract");
  assert.equal(aboutProductVersion({ appVersion: "0.17.2" }), "WGS Extract 0.17.2");
  assert.equal(aboutProductVersion({ cliVersion: "0.17.2" }), "WGS Extract 0.17.2");
  assert.equal(formatAppVersion("0.17.2", true), "0.17.2 (dev)");
  assert.equal(formatAppVersion(" ", true), "");
});

test("#2907: About reads shell metadata without checking for updates", (t) => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "window");
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, "window", previous);
    else Reflect.deleteProperty(globalThis, "window");
  });
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { WGSEXTRACT_GUI_APPLICATION_VERSION: "0.17.2" },
  });
  assert.equal(aboutVersions().appVersion, "0.17.2");
  assert.equal(aboutVersions().appVersionDev, false);
  const settings: DesktopSettings = {
    appVersion: " ",
    path: "",
    target: "",
    values: { keep_awake: false },
    workspace: "",
    bundleWorkspace: "",
    ui: "next",
    network: { consent: "deferred", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
  };
  assert.equal(aboutVersions(settings).appVersion, "0.17.2");
  settings.appVersion = "0.17.1";
  assert.equal(aboutVersions(settings).appVersion, "0.17.1");
  assert.equal(aboutVersions(settings, "0.17.3").appVersion, "0.17.3");
  Reflect.deleteProperty(globalThis, "window");
  assert.equal(aboutVersions().appVersion, undefined);
});

test("#2907: component labels follow the selected language without unknown placeholders", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("de");
  assert.deepEqual(aboutVersionRows({ appVersion: "0.17.2", appVersionDev: true, daemonVersion: "abc123" }), [
    { id: "app", label: "Desktop-App", value: "0.17.2 (Entwicklung)" },
    { id: "daemon", label: "Hintergrunddienst", value: "abc123" },
  ]);
});

test("#2907: Copy versions includes the product and known support details only", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("de");
  assert.equal(
    formatVersionsForCopy({
      appVersion: "0.17.1",
      bundleVersion: "0.17.2",
      daemonVersion: "abc123",
      cliVersion: "0.17.3",
      hostName: "Lab desktop",
    }),
    "WGS Extract 0.17.2\nDesktop app: 0.17.1\nBackground service: abc123\nCommand line: 0.17.3\nComputer name: Lab desktop"
  );
  assert.equal(
    formatVersionsForCopy({ appVersion: "0.17.2", appVersionDev: true }),
    "WGS Extract 0.17.2 (dev)\nDesktop app: 0.17.2 (dev)"
  );
  assert.equal(formatVersionsForCopy({}), "WGS Extract");
});

test("#2907: Copy versions includes only a known computer name", () => {
  assert.equal(
    formatVersionsForCopy({ bundleVersion: "0.17.2", hostName: " Lab desktop " }),
    "WGS Extract 0.17.2\nComputer name: Lab desktop"
  );
  for (const hostName of [undefined, "", " "]) {
    assert.equal(formatVersionsForCopy({ bundleVersion: "0.17.2", hostName }), "WGS Extract 0.17.2");
  }
});
