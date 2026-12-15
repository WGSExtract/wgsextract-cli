import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

let sharedUrl;
let sharedBrowser;

async function withStatesPage(options, fn) {
  const url = sharedUrl;
  const origin = new URL(url).origin;
  const context = await sharedBrowser.newContext(options);
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    await context.route(/^https?:\/\//, (route) => {
      if (new URL(route.request().url()).origin !== origin) return route.abort();
      return route.continue();
    });
    page = await context.newPage();
    result = await fn(page, url);
  } catch (error) {
    primaryError = error;
    hasPrimaryError = true;
  } finally {
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        teardownErrors.push(error);
      }
    }
    try {
      await context.close();
    } catch (error) {
      teardownErrors.push(error);
    }
  }
  if (hasPrimaryError) {
    if (teardownErrors.length > 0) {
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "States page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) throw new globalThis.AggregateError(teardownErrors, "States page teardown failed");
  return result;
}

describe("states", { concurrency: 2 }, () => {
  const previewCleanups = [];
  const browserCleanups = [];
  const suiteAbort = new AbortController();
  const previewScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      previewCleanups.push(cleanup);
    },
  };
  const browserScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      browserCleanups.push(cleanup);
    },
  };

  before(async (t) => {
    const onAbort = () => suiteAbort.abort();
    t.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const previewPromise = startPreview(previewScope);
      const browserPromise = launchBrowser(browserScope);
      void previewPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      const [previewResult, browserResult] = await Promise.allSettled([previewPromise, browserPromise]);
      if (previewResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [previewResult, browserResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1 ? errors[0] : new globalThis.AggregateError(errors, "States suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
    // Close browser before stopping preview so in-flight contexts settle cleanly.
    for (const cleanup of [...previewCleanups.splice(0), ...browserCleanups.splice(0)].reverse()) {
      try {
        await cleanup();
      } catch (error) {
        errors.push(error);
      }
    }
    sharedUrl = undefined;
    sharedBrowser = undefined;
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "States suite teardown failed");
  });

  test(
    "#1992: States previews recovery without treating examples as live jobs or permissions",
    { timeout: 30_000 },
    async () => {
      await withStatesPage({ viewport: { width: 390, height: 844 } }, async (page, url) => {
        const mutations = [];
        page.on("request", (request) => {
          if (request.method() !== "GET") mutations.push(request.url());
        });
        await page.goto(`${url}/next/states`, { waitUntil: "domcontentloaded" });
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
        await page.goBack({ waitUntil: "domcontentloaded" });
        await main.getByRole("link", { name: "Try an example" }).press("Enter");
        await page.waitForURL(/\/next\/references\/examples$/);
        assert.deepEqual(mutations, []);
      });
    }
  );

  test(
    "#1992: Library leaves its loading state and offers a working retry and example link",
    { timeout: 30_000 },
    async () => {
      await withStatesPage({}, async (page, url) => {
        const respond = Promise.withResolvers();
        try {
          await page.route("**/v1/library", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
          await page.route(
            "**/v1/library",
            async (route) => {
              await respond.promise;
              await route.abort();
            },
            { times: 1 }
          );
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.getByRole("main").getByRole("status").getByText("Loading library…", { exact: false }).waitFor();
          respond.resolve();
          await page.getByRole("main").getByRole("status").getByRole("button", { name: "Try again" }).click();
          await page.getByRole("heading", { name: "Add your first genome" }).waitFor();
          await page.getByRole("link", { name: "Try an example" }).click();
          await page.waitForURL(/\/next\/references\/examples$/);
        } finally {
          respond.resolve();
        }
      });
    }
  );
});
