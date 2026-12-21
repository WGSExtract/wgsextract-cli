import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

for (const width of [1440, 390]) {
  test(`#2907 B14: remote stats loading holds results geometry and removes an empty section at ${width}px`, async (t) => {
    const url = await startPreview(t, [], {}, { dev: true });
    const page = await (await launchBrowser(t)).newPage({ viewport: { width, height: 900 } });
    t.after(() => page.close());
    await page.goto(`${url}/next/`);
    await page.locator('#app[data-state="ready"]').waitFor();
    for (const measured of [false, true]) {
      await page.evaluate(
        async ({ hasMeasurements, fixtureUrl }) => {
          const source = await fetch("/next/src/main.ts").then((response) => response.text());
          const svelteUrl = source.match(/from\s+"([^"]*svelte[^"]*)"/)?.[1];
          if (!svelteUrl) throw new Error("Could not resolve Vite's Svelte module");
          const [{ mount, unmount }, { default: Fixture }] = await Promise.all([import(svelteUrl), import(fixtureUrl)]);
          if (globalThis.remoteStatsFixture) await unmount(globalThis.remoteStatsFixture);
          document.getElementById("remote-stats-fixture")?.remove();
          const target = document.createElement("div");
          target.id = "remote-stats-fixture";
          document.body.append(target);
          const file = {
            id: "chip",
            name: "sample.txt",
            tag: "RAW",
            size_gb: 0.005,
            status: "ready",
            kit: "Header chip",
          };
          const saved = hasMeasurements
            ? [
                {
                  file,
                  job: {
                    id: "measured-chip",
                    op: "microarray/identify",
                    status: "succeeded",
                    result: {
                      metrics: { probes: 700000, build: "hg38" },
                      details: { vendor_version: "Measured chip" },
                    },
                  },
                },
              ]
            : [];
          const history = new Promise((resolve) => {
            globalThis.releaseRemoteStats = () => resolve(saved);
          });
          globalThis.remoteStatsFixture = mount(Fixture, { target, props: { file, history } });
          await new Promise((resolve) => globalThis.queueMicrotask(resolve));
        },
        {
          hasMeasurements: measured,
          fixtureUrl: `/next/@fs${new URL("./fixtures/PersonMicroarrayStatsRemote.svelte", import.meta.url).pathname}`,
        }
      );
      const section = page.locator("#remote-stats-fixture #person-microarray-stats");
      await section.locator('[aria-busy="true"]').waitFor();
      assert.equal(await section.locator(".skeleton-bar").count(), 6);
      const following = page.locator("#after-remote-stats");
      const before = await following.boundingBox();
      const beforeSection = await section.boundingBox();
      await page.evaluate(() => globalThis.releaseRemoteStats());
      if (!measured) {
        await section.waitFor({ state: "detached" });
        assert.equal(await page.locator("#remote-stats-fixture > :not(#after-remote-stats)").count(), 0);
        assert.ok((await following.boundingBox()).y < before.y, "Empty history removes the reserved section");
      } else {
        await section.getByText("Measured chip", { exact: true }).waitFor(); // locator-guard: dynamic — fixture measured chip
        assert.match(await section.locator("dl:not(.reserved)").textContent(), /700,000/);
        assert.equal(await section.getByRole("link", { name: "View saved result", exact: true }).count(), 1);
        assert.equal(await section.getByRole("button").count(), 0);
        const after = await following.boundingBox();
        const afterSection = await section.boundingBox();
        assert.ok(Math.abs(after.y - before.y) <= 1, `Following content moved ${after.y - before.y}px`);
        assert.ok(
          Math.abs(afterSection.height - beforeSection.height) <= 1,
          "Stats section retains its loading height"
        );
      }
    }
  });
}
