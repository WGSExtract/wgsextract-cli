import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test(
  "#1992: States previews recovery without treating examples as live jobs or permissions",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    const mutations = [];
    page.on("request", (request) => {
      if (request.method() !== "GET") mutations.push(request.url());
    });
    await page.goto(`${url}/next/states`);
    const main = page.getByRole("main");
    await main.getByRole("heading", { name: "Empty, loading and error states" }).waitFor();
    await main.getByRole("heading", { name: "Add your first genome" }).waitFor();
    await main.getByText("Reading the header of example.bam…").waitFor();
    await main.getByText("The viewer couldn’t open a file").waitFor();
    await main.getByText("Not enough space to realign").waitFor();
    assert.equal(await main.getByRole("button", { name: "Ask on the computer" }).isDisabled(), true);
    assert.equal(await main.getByRole("button", { name: "Allow once" }).isDisabled(), true);
    assert.equal(await main.getByRole("alert").count(), 0);
    await assertMainFits(page);
    await main.getByText("No result details were recorded for this job.").waitFor();
    await main.getByRole("link", { name: "Review reference data" }).press("Enter");
    await page.waitForURL(/\/next\/references\/genomes$/);
    await page.goBack();
    await main.getByRole("link", { name: "Try an example" }).press("Enter");
    await page.waitForURL(/\/next\/references\/examples$/);
    assert.deepEqual(mutations, []);
  }
);

test(
  "#1992: Library leaves its loading state and offers a working retry and example link",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    const respond = Promise.withResolvers();
    t.after(() => respond.resolve());
    await page.route("**/v1/library", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route(
      "**/v1/library",
      async (route) => {
        await respond.promise;
        await route.abort();
      },
      { times: 1 }
    );
    await page.goto(`${url}/next/`);
    await page.getByRole("main").getByRole("status").getByText("Loading library…", { exact: false }).waitFor();
    respond.resolve();
    await page.getByRole("main").getByRole("status").getByRole("button", { name: "Try again" }).click();
    await page.getByRole("heading", { name: "Add your first genome" }).waitFor();
    await page.getByRole("link", { name: "Try an example" }).click();
    await page.waitForURL(/\/next\/references\/examples$/);
  }
);
