import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("#2907 B14: remote microarray stats omits an empty section but retains measured results", async (t) => {
  const url = await startPreview(t, [], {}, { dev: true });
  const page = await (await launchBrowser(t)).newPage();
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
                  result: { metrics: { probes: 700000, build: "hg38" }, details: { vendor_version: "Measured chip" } },
                },
              },
            ]
          : [];
        globalThis.remoteStatsFixture = mount(Fixture, { target, props: { file, saved } });
        await new Promise((resolve) => globalThis.queueMicrotask(resolve));
      },
      {
        hasMeasurements: measured,
        fixtureUrl: `/next/@fs${new URL("./fixtures/PersonMicroarrayStatsRemote.svelte", import.meta.url).pathname}`,
      }
    );
    const section = page.locator("#remote-stats-fixture #person-microarray-stats");
    if (!measured) {
      assert.equal(await section.count(), 0);
    } else {
      await section.getByText("Measured chip", { exact: true }).waitFor(); // locator-guard: dynamic — fixture measured chip
      assert.match(await section.locator("dl").textContent(), /700,000/);
      assert.equal(await section.getByRole("link", { name: "View saved result", exact: true }).count(), 1);
      assert.equal(await section.getByRole("button").count(), 0);
    }
  }
});
