import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = new URL("../../../out/ui-ann/", import.meta.url);

test("#2887: person and file sex evidence show decorative male and female icons only", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  await mkdir(output, { recursive: true });
  for (const width of [1512, 390]) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme: "dark" });
    t.after(() => page.close());
    const personId = "annotation-sex-person";
    let value = "Male";
    const evidence = (value) => ({ value, declared: true, confidence: "high", method: "declared" });
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: {
          version: "1",
          people: [
            {
              id: personId,
              name: "Alex Example",
              sex_evidence: evidence(value),
              files: ["Male", "Female", "Unknown"].map((sex, index) => ({
                id: `annotation-file-${index}`,
                name: `sample-${index}.bam`,
                tag: "BAM",
                size_gb: 2,
                status: "ready",
                path: `/fixture/sample-${index}.bam`,
                readiness: { index: "present" },
                observed_sex: evidence(sex),
                sex_evidence: evidence(sex),
              })),
            },
          ],
          unassigned: [],
        },
      })
    );
    for (const sex of ["Male", "Female", "Unknown", "Ambiguous", "Other"]) {
      value = sex;
      await page.goto(`${url}/next/people/${slugFor(personId)}`);
      const fact = page.locator(".person-sex-value");
      await fact.getByText(sex, { exact: true }).waitFor();
      const icon = fact.locator("svg");
      assert.equal(await icon.count(), sex === "Male" || sex === "Female" ? 1 : 0);
      if (sex === "Male" || sex === "Female") {
        assert.equal(await icon.getAttribute("aria-hidden"), "true");
        assert.equal(await fact.locator(sex === "Male" ? ".lucide-mars" : ".lucide-venus").count(), 1);
      }
      assert.equal(await page.locator(".person-sex-details").count(), 0);
      assert.equal(await page.getByText("Sex evidence by file", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 removed disclosure text must remain absent
      await assertMainFits(page);
      if (sex === "Male" || sex === "Female") {
        await page.screenshot({ path: fileURLToPath(new URL(`person-${sex.toLowerCase()}-${width}.png`, output)) });
      }
    }
  }
});
