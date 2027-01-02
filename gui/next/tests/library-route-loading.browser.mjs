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
    await page.unroute(chunk);
    await retry.click();
    await page.getByRole("heading", { level: 1, name, exact: true }).waitFor();
    assert.deepEqual(errors, []);
  });
}
