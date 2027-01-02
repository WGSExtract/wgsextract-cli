import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const person = {
  id: "lazy-person",
  name: "Alex Example",
  files: [{ id: "lazy-file", name: "example.bam", tag: "BAM", status: "ready", size_gb: 2 }],
};
const personPath = `/next/people/${slugFor(person.id)}`;
const filePath = `${personPath}/files/${slugFor(person.files[0].id)}`;

async function openLibrary(t) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  t.after(() => page.close());
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { version: "1", people: [person], unassigned: [] } })
  );
  return { page, url };
}

test("#2785: Library defers person and file views until navigation and reuses them", async (t) => {
  const { page, url } = await openLibrary(t);
  const chunks = [];
  page.on("request", (request) => {
    const match = /\/assets\/(PersonPage|FileDetailPage)-[^/]+\.js$/.exec(new URL(request.url()).pathname);
    if (match) chunks.push(match[1]);
  });
  await page.goto(`${url}/next/`);
  await page.getByRole("table", { name: "Library", exact: true }).waitFor();
  assert.deepEqual(chunks, []);
  await page.locator(".person-nav", { hasText: person.name }).click();
  await page.getByRole("heading", { level: 1, name: person.name, exact: true }).waitFor();
  assert.deepEqual(chunks, ["PersonPage"]);
  await page.locator("a.file-title-link", { hasText: person.files[0].name }).click();
  await page.getByRole("heading", { level: 1, name: person.files[0].name, exact: true }).waitFor();
  assert.deepEqual(chunks, ["PersonPage", "FileDetailPage"]);
  await page.goBack();
  await page.getByRole("heading", { level: 1, name: person.name, exact: true }).waitFor();
  await page.goForward();
  await page.getByRole("heading", { level: 1, name: person.files[0].name, exact: true }).waitFor();
  assert.deepEqual(chunks, ["PersonPage", "FileDetailPage"]);
});

for (const [path, name] of [
  [personPath, person.name],
  [filePath, person.files[0].name],
]) {
  test(`#2785: direct Library detail route ${path} renders its content`, async (t) => {
    const { page, url } = await openLibrary(t);
    await page.goto(`${url}${path}`);
    await page.getByRole("heading", { level: 1, name, exact: true }).waitFor();
    assert.equal(await page.locator("#app").getAttribute("data-state"), "ready");
  });
}

for (const [view, name] of [
  ["PersonPage", person.name],
  ["FileDetailPage", person.files[0].name],
]) {
  test(`#2785: ${view} chunk failure can be retried without leaving Library`, async (t) => {
    const { page, url } = await openLibrary(t);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(`${url}/next/`);
    await page.getByRole("table", { name: "Library", exact: true }).waitFor();
    if (view === "FileDetailPage") {
      await page.locator(".person-nav", { hasText: person.name }).click();
      await page.getByRole("heading", { level: 1, name: person.name, exact: true }).waitFor();
    }
    const chunk = new RegExp(`/assets/${view}-[^/]+\\.js$`);
    await page.route(chunk, (route) => route.abort());
    const opener =
      view === "PersonPage"
        ? page.locator(".person-nav", { hasText: person.name })
        : page.locator("a.file-title-link", { hasText: person.files[0].name });
    await opener.click();
    const retry = page.getByRole("button", { name: "Try again", exact: true });
    await retry.waitFor();
    const notice = page.locator(".state-notice[data-kind='failed']");
    assert.equal(
      await notice.locator("strong").textContent(),
      view === "PersonPage" ? "Couldn’t load the person page." : "Couldn’t load the file page."
    );
    assert.equal(await notice.getAttribute("role"), "alert");
    await page.unroute(chunk);
    await retry.click();
    await page.getByRole("heading", { level: 1, name, exact: true }).waitFor();
    assert.deepEqual(errors, []);
  });
}

for (const [view, name, loading] of [
  ["PersonPage", person.name, "Loading person page…"],
  ["FileDetailPage", person.files[0].name, "Loading file page…"],
]) {
  test(`#2785: held ${view} chunk announces loading and preserves navigation focus`, async (t) => {
    const { page, url } = await openLibrary(t);
    await page.goto(`${url}/next/`);
    await page.getByRole("table", { name: "Library", exact: true }).waitFor();
    if (view === "FileDetailPage") {
      await page.locator(".person-nav", { hasText: person.name }).click();
      await page.getByRole("heading", { level: 1, name: person.name, exact: true }).waitFor();
    }
    const held = Promise.withResolvers();
    const requested = Promise.withResolvers();
    const chunk = new RegExp(`/assets/${view}-[^/]+\\.js$`);
    await page.route(chunk, async (route) => {
      requested.resolve();
      await held.promise;
      await route.continue();
    });
    try {
      const opener =
        view === "PersonPage"
          ? page.locator(".person-nav", { hasText: person.name })
          : page.locator("a.file-title-link", { hasText: person.files[0].name });
      await opener.click();
      await requested.promise;
      const state = page.locator(".loading-state");
      await state.waitFor();
      assert.equal(await state.getAttribute("role"), "status");
      assert.equal(await state.locator(".loading-label").textContent(), loading);
      await page.waitForFunction(() => document.activeElement?.id === "main-content");
      held.resolve();
      await page.getByRole("heading", { level: 1, name, exact: true }).waitFor();
      assert.equal(await page.evaluate(() => document.activeElement?.id), "main-content");
    } finally {
      held.resolve();
      await page.unroute(chunk);
    }
  });
}
