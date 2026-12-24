import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { buildClassicClient } from "./classic-client-build.mjs";

test("#2914: Classic keeps the Library visible but read-only until its refresh settles", async (t) => {
  const client = await buildClassicClient();
  t.after(client.dispose);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const origin = "http://127.0.0.1:48121";
  const datasets = JSON.parse(
    await readFile(new URL("../../examples/WGSExtract/pages/datasets.json", import.meta.url), "utf8")
  );
  const section = datasets.sections.find(({ id }) => id === "mygenomes-library");
  const control = section.controls.find(({ id }) => id === "mygenomes_entries");
  const payload = (name) => ({
    rows: [{ id: "sample", title: name, values: { kind: "genome" } }],
  });
  let requests = 0;
  const second = Promise.withResolvers();
  const third = Promise.withResolvers();
  t.after(() => {
    second.resolve();
    third.resolve();
  });
  await page.route(`${origin}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/") return route.fulfill({ contentType: "text/html", body: "<main></main>" });
    if (path === "/api/datasource") {
      requests += 1;
      if (requests === 1) return route.fulfill({ json: payload("Original sample") });
      if (requests === 2) {
        await second.promise;
        return route.fulfill({ json: payload("Updated sample") });
      }
      await third.promise;
      return route.fulfill({ status: 503, json: { error: "Could not read the library." } });
    }
    if (path.startsWith("/web/") || path.startsWith("/shared/"))
      return route.fulfill({ contentType: "text/javascript", body: await readFile(client.root + path, "utf8") });
    return route.fulfill({ status: 404 });
  });
  await page.goto(origin);
  const refresh = await page.evaluateHandle(
    async ({ datasets, sectionID, control }) => {
      const { state } = await import("/web/src/client/state.js");
      const { invalidateAfterAction } = await import("/web/src/client/list-cache.js");
      const { setRender } = await import("/web/src/client/rerender.js");
      const { renderControl } = await import("/web/src/client/view/controls.js");
      Object.assign(state, {
        manifest: { pages: [datasets] },
        uiMode: "advanced",
        labels: { loadingTitle: "Loading" },
      });
      const root = document.querySelector("main");
      const render = () => {
        root.innerHTML = renderControl(control, {}, { pageID: datasets.id, sectionID });
      };
      setRender(render);
      render();
      return () => {
        invalidateAfterAction({ command: { arguments: ["library", "set"] } }, datasets.id);
        render();
      };
    },
    { datasets, sectionID: section.id, control }
  );
  const select = page.locator('[data-action-id="mygenomes-select"]');
  await page.getByText("Original sample", { exact: true }).waitFor();
  assert.equal(await select.count(), 1);

  await refresh.evaluate((refreshList) => refreshList());
  assert.equal(await page.getByText("Original sample", { exact: true }).isVisible(), true);
  assert.equal(await page.getByText("Loading", { exact: true }).isVisible(), true);
  assert.equal(await select.count(), 0);

  second.resolve();
  await page.getByText("Updated sample", { exact: true }).waitFor();
  assert.equal(await select.count(), 1);
  assert.equal(await page.getByText("Original sample", { exact: true }).count(), 0);

  await refresh.evaluate((refreshList) => refreshList());
  const failed = page.waitForResponse(
    (response) => response.url().endsWith("/api/datasource") && response.status() === 503
  );
  third.resolve();
  await failed;
  await page.getByText("Updated sample", { exact: true }).waitFor({ state: "detached" });
  assert.equal(requests, 3);
});
