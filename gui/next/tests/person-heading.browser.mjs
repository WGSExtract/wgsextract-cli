import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = new URL("../../../out/ui-ann/", import.meta.url);

for (const width of [1512, 390]) {
  test(`#2887: person heading omits the file summary at ${width}px without removing notes, sidebar counts or search`, async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme: "dark" });
    t.after(() => page.close());
    const personId = "annotation-heading-person";
    const note = "Fictional example person. No real genome data.";
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: {
          version: "1",
          people: [
            {
              id: personId,
              name: "Alex Example",
              note,
              first_tested: "2020",
              files: ["BAM", "VCF", "RAW", "FASTQ", "cFASTA", "hFASTA"].map((tag, index) => ({
                id: `annotation-heading-file-${index}`,
                name: `example-${index}.${tag.toLowerCase()}`,
                tag,
                size_gb: 2,
                status: "ready",
              })),
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.goto(`${url}/next/people/${slugFor(personId)}`);
    const heading = page.locator("header.person-heading");
    await heading.getByRole("heading", { name: "Alex Example", level: 1 }).waitFor(); // locator-guard: dynamic — fixture person name (#2887)
    await heading.getByText(note, { exact: true }).waitFor();
    assert.equal(await heading.locator(".person-meta-line").count(), 0);
    assert.doesNotMatch(
      await heading.innerText(),
      /6 files|Aligned sequencing reads|Variant calls|Microarray genotyping result|Raw sequencing reads|First tested/
    );
    // The sidebar retains its file count even when it lives in the mobile drawer.
    assert.match(await page.locator(".person-nav[aria-current='page']").textContent(), /Alex Example\s+6 files/);
    await page.keyboard.press("Meta+k");
    const search = page.getByRole("dialog");
    await search.waitFor();
    await search.getByRole("searchbox").fill("example-0.bam");
    await search.getByRole("link", { name: "example-0.bam Alex Example" }).waitFor(); // locator-guard: dynamic — fixture file and person names (#2887)
    await search.getByRole("button", { name: "Close", exact: true }).click();
    await search.waitFor({ state: "hidden" });
    await assertMainFits(page);
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: fileURLToPath(new URL(`person-heading-${width}.png`, output)) });
  });
}
