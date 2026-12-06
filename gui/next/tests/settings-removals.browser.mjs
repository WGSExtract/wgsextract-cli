import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const workspace = "/fixture/workspace";
const config = `${workspace}/config.toml`;

async function openSettings(t, options = {}) {
  const { locale = "en-US", remote = false, initialAllowRemovals = false, initialRestartRequired = false } = options;
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 }, locale });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route(
    (address) => address.origin !== new URL(url).origin,
    (route) => route.abort()
  );
  let allowRemovals = initialAllowRemovals;
  let restartRequired = initialRestartRequired;
  const saves = [];
  await page.route("**/api/next/settings/storage", (route) => route.fulfill({ json: { placement: {} } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        workspace,
        bundleWorkspace: "/fixture/app",
        path: config,
        target: config,
        workspaceRevision: "rev-2195",
        displayPath: "{{usersWorkspace}}/config.toml",
        allowedRoots: [],
        allowedRootLabels: [],
        removalsRestartRequired: restartRequired,
        remote,
        values: {
          keep_awake: false,
          atomic_outputs: false,
          allow_removals: allowRemovals,
          server_max_jobs: 1,
        },
        ui: "next",
        network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
      },
    })
  );
  await page.route("**/api/next/settings/save", (route) => {
    const body = route.request().postDataJSON();
    saves.push(body.values);
    if (remote && Object.hasOwn(body.values, "allow_removals")) {
      return route.fulfill({ status: 403, json: { error: "This action is only available on this computer." } });
    }
    if (Object.hasOwn(body.values, "allow_removals")) {
      allowRemovals = body.values.allow_removals;
      restartRequired = allowRemovals !== initialAllowRemovals;
    }
    return route.fulfill({
      json: {
        values: {
          keep_awake: false,
          atomic_outputs: false,
          allow_removals: allowRemovals,
          server_max_jobs: 1,
        },
        removalsRestartRequired: restartRequired,
      },
    });
  });
  await page.goto(`${url}/next/#settings`);
  return { page, saves };
}

test("#2195: Allow confirmed removals defaults off, explains scope, saves locally, and shows restart notice", async (t) => {
  const { page, saves } = await openSettings(t);
  const toggle = page.getByRole("checkbox", { name: /Allow confirmed removals/ });
  await toggle.waitFor();
  assert.equal(await toggle.isChecked(), false);
  assert.equal(await toggle.isDisabled(), false);

  // Scope explanation names every enabled removal category, explicit confirmation, and restart requirement.
  const field = page.locator(".allow-removals-setting");
  const description = await field.innerText();
  for (const phrase of [
    "alignment and VCF indexes",
    "sample sex and platform overrides",
    "installed reference genomes",
    "reference data",
    "VEP caches",
    "test genome",
    "explicit confirmation",
    "restarting WGS Extract",
  ]) {
    assert.ok(description.includes(phrase), `Expected scope description to include "${phrase}", got: ${description}`);
  }
  assert.equal(await field.getByRole("status").count(), 0);

  // Toggling on and saving sends allow_removals: true and shows the restart status notice.
  await toggle.check();
  await page.getByRole("button", { name: "Save settings", exact: true }).click();
  await field
    .getByRole("status")
    .filter({ hasText: /Restart WGS Extract to apply the removal setting/ })
    .waitFor();
  assert.deepEqual(saves, [{ allow_removals: true }]);
  assert.equal(await toggle.isChecked(), true);

  // Persists across reload and keeps the restart notice visible until restart.
  await page.reload();
  const reloadedToggle = page.getByRole("checkbox", { name: /Allow confirmed removals/ });
  await reloadedToggle.waitFor();
  assert.equal(await reloadedToggle.isChecked(), true);
  await page
    .locator(".allow-removals-setting")
    .getByRole("status")
    .filter({ hasText: /Restart WGS Extract to apply the removal setting/ })
    .waitFor();
});

test("#2195: remote/phone sessions cannot toggle Allow confirmed removals", async (t) => {
  const { page, saves } = await openSettings(t, { remote: true });
  const toggle = page.getByRole("checkbox", { name: /Allow confirmed removals/ });
  await toggle.waitFor();
  assert.equal(await toggle.isChecked(), false);
  assert.equal(await toggle.isDisabled(), true);
  await page
    .locator(".allow-removals-setting")
    .getByText(/Only changeable on this computer/)
    .waitFor();
  assert.equal(await page.getByRole("button", { name: "Save settings", exact: true }).isDisabled(), true);
  assert.deepEqual(saves, []);
});

test("#2195: Allow confirmed removals is localized in all four locales without overflow", async (t) => {
  const expected = [
    ["en-US", "en", "Allow confirmed removals"],
    ["de", "de", "Bestätigte Entfernungen zulassen"],
    ["fr", "fr", "Autoriser les suppressions confirmées"],
    ["pt-BR", "pt-BR", "Permitir remoções confirmadas"],
  ];
  for (const [locale, lang, label] of expected) {
    await t.test(locale, async (t) => {
      const { page } = await openSettings(t, { locale, initialAllowRemovals: true, initialRestartRequired: true });
      await page.locator(`html[lang="${lang}"]`).waitFor();
      const toggle = page.getByRole("checkbox", { name: new RegExp(label) });
      await toggle.waitFor();
      assert.equal(await toggle.isChecked(), true);
      await page.locator(".allow-removals-setting").getByRole("status").waitFor();
      assert.doesNotMatch(await page.locator(".allow-removals-setting").innerText(), /\{\{/);
      await assertMainFits(page);
    });
  }
});
