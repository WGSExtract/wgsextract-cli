import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

for (const surface of [
  "batch-diagnostic",
  "batch-job",
  "batch-job-legacy",
  "batch-sheet",
  "batch-sheet-fr",
  "batch-tasks",
  "person-job",
  "person-job-legacy",
  "calc",
]) {
  for (const assigned of surface.startsWith("person-job") ? [true] : [true, false]) {
    test(
      `#3015: ${surface} repair link retains ${assigned ? "person-owned" : "unassigned"} source`,
      { timeout: 45_000 },
      async (t) => {
        const url = await startPreview(t, [], {}, { dev: true });
        const french = surface === "batch-sheet-fr";
        const page = await (await launchBrowser(t)).newPage(french ? { locale: "fr" } : {});
        t.after(() => page.close());
        page.setDefaultTimeout(12_000);
        const file = {
          id: "source",
          name: "synthetic # %.bam",
          location: "/fixture/synthetic # %.bam",
          tag: "BAM",
          size_gb: 0.001,
          status: "ready",
        };
        const person = assigned ? { id: "owner", name: "Synthetic sample", files: [file] } : undefined;
        await page.goto(`${url}/next/`);
        await page.locator('#app[data-state="ready"]').waitFor();
        await page.evaluate(
          async ({ fixtureUrl, surface, person, file }) => {
            const source = await fetch("/next/src/main.ts").then((response) => response.text());
            const svelteUrl = source.match(/from\s+"([^"]*svelte[^"]*)"/)?.[1];
            if (!svelteUrl) throw new Error("Could not resolve Vite's Svelte module");
            const [{ mount }, { default: Fixture }] = await Promise.all([import(svelteUrl), import(fixtureUrl)]);
            const target = document.createElement("div");
            target.id = "repair-fixture";
            target.style.cssText = "position: fixed; inset: 0; z-index: 9999; background: white; overflow: auto";
            document.body.append(target);
            mount(Fixture, { target, props: { surface, person, file } });
          },
          {
            fixtureUrl: `/next/@fs${new URL("./fixtures/LibraryRepairLinks.svelte", import.meta.url).pathname}`,
            surface: french ? "batch-sheet" : surface,
            person,
            file,
          }
        );
        const fixture = page.locator("#repair-fixture");
        if (surface.startsWith("batch-job") || surface === "batch-diagnostic" || surface === "batch-tasks")
          await fixture.locator(".batch-outcomes > summary").click();
        if (surface === "batch-sheet" || french) {
          const summary = fixture.getByRole("dialog").locator("summary").first();
          assert.equal(
            (await summary.innerText()).replace(/\s+/g, " ").trim(),
            french ? "1 demande une décision" : "1 needs a decision"
          );
          await summary.click();
        }
        const link = fixture.getByRole("link", {
          name: french ? "Ouvrir la réparation de l’index" : "Open index repair",
          exact: true,
        });
        const target = new URL(await link.getAttribute("href"), url);
        assert.ok(target.pathname.split("/")[4]?.endsWith(slugFor("owner")) || !assigned);
        if (!assigned) assert.equal(target.pathname.split("/")[4], "unassigned");
        assert.ok(target.pathname.split("/")[5]?.endsWith(slugFor(file.id)));
        assert.equal(target.searchParams.get("op"), "reads/index");
      }
    );
  }
}
