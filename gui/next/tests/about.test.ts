import assert from "node:assert/strict";
import test from "node:test";
import { aboutVersionRows, formatAppVersion, formatVersionsForCopy, PROJECT_REPOSITORY_URL } from "../src/about.ts";
import { activeLocale, setLocale } from "../src/locale.ts";

test("#2204: About exposes the canonical project repository URL", () => {
  assert.equal(PROJECT_REPOSITORY_URL, "https://github.com/WGSExtract/wgsextract-cli");
});

test("#2204: aboutVersionRows formats app, bundle and CLI versions with fallbacks", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");

  assert.deepEqual(aboutVersionRows({ appVersion: " 0.14.0 ", bundleVersion: "0.14.0", cliVersion: "0.14.1" }), [
    { id: "app", label: "App version", value: "0.14.0" },
    { id: "bundle", label: "Bundle version", value: "0.14.0" },
    { id: "cli", label: "CLI version", value: "0.14.1" },
  ]);

  assert.equal(formatAppVersion("0.14.0", true), "0.14.0 (dev)");
  assert.equal(formatAppVersion("   ", true), "");

  assert.deepEqual(aboutVersionRows({ appVersion: " ", bundleVersion: undefined, cliVersion: "" }), [
    { id: "app", label: "App version", value: "Not available" },
    { id: "bundle", label: "Bundle version", value: "Not available" },
    { id: "cli", label: "CLI version", value: "Not available" },
  ]);
});

test("#2204: aboutVersionRows follows the selected language", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("de");

  assert.deepEqual(aboutVersionRows({ appVersion: "0.14.0", appVersionDev: true, bundleVersion: "0.14.0" }), [
    { id: "app", label: "App-Version", value: "0.14.0 (Entwicklung)" },
    { id: "bundle", label: "Paketversion", value: "0.14.0" },
    { id: "cli", label: "CLI-Version", value: "Nicht verfügbar" },
  ]);
});

test("#2204: formatVersionsForCopy produces clean bug-report lines", () => {
  assert.equal(
    formatVersionsForCopy({ appVersion: "0.14.0", bundleVersion: "0.14.0", cliVersion: "0.14.1" }),
    "App version: 0.14.0\nBundle version: 0.14.0\nCLI version: 0.14.1"
  );
  assert.equal(
    formatVersionsForCopy({ appVersion: "0.14.0", appVersionDev: true }),
    "App version: 0.14.0 (dev)\nBundle version: unknown\nCLI version: unknown"
  );
  assert.equal(formatVersionsForCopy({}), "App version: unknown\nBundle version: unknown\nCLI version: unknown");
});
