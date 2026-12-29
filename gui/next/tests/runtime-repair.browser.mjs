import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test, { before, after } from "node:test";
import path from "node:path";
import { buildClassicClient } from "./classic-client-build.mjs";

import { createServer } from "vite";
import { launchBrowser } from "./browser.mjs";
import { parse } from "smol-toml";
import { lucideDirectImports } from "../scripts/lucide-direct.mjs";

let client;
before(async () => {
  client = await buildClassicClient();
});
after(() => client?.dispose());

const repair = {
  cliRuntimeError: "Run Setup again to repair the saved WGS Extract environment.",
  cliRuntimeErrorCode: "setup_required",
};
const rejected = { status: 503, json: { code: "setup_required", error: repair.cliRuntimeError } };
const session = {
  id: "session",
  locus: "chr1:1-4",
  files: {
    reference: { fastaURL: "/reference.fa", indexURL: "/reference.fa.fai" },
    tracks: [{ name: "sample.bam", format: "bam", type: "alignment", url: "/sample.bam", indexURL: "/sample.bam.bai" }],
  },
};

async function fixture(t) {
  const server = await createServer({
    base: "/",
    server: { host: "127.0.0.1", port: 0, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
    // Nothing pre-bundles here, so a barrel import would load all ~4,600 Lucide modules on each page.
    plugins: [{ ...lucideDirectImports(), apply: "serve" }],
    appType: "custom",
  });
  server.middlewares.use("/fixture", async (_req, res) => {
    res.setHeader("Content-Type", "text/html");
    res.end(
      await server.transformIndexHtml(
        "/fixture",
        '<meta name="gfc-api-token" content="test-shell"><main></main><script type="module" src="/tests/fixtures/runtime-repair.mjs"></script>'
      )
    );
  });
  await server.listen();
  let page;
  t.after(async () => {
    try {
      await page?.close();
    } finally {
      await server.close();
    }
  });
  const browser = await launchBrowser(t);
  page = await browser.newPage();
  page.setDefaultTimeout(10000);
  page.on("pageerror", (error) => console.error("fixture page:", error));
  const origin = `http://127.0.0.1:${server.httpServer.address().port}`;
  const catalogues = {
    fr: parse(await readFile(new URL("../../resources/BuiltinStrings/strings.fr.toml", import.meta.url), "utf8")),
  };
  const strings = Object.fromEntries(
    Object.entries(catalogues.fr)
      .filter(([k]) => k.startsWith("viewer."))
      .map(([k, v]) => [k.slice(7), v])
  );
  await page.route("**/api/manifest", (route) =>
    route.fulfill({
      json: {
        localizationCode: "fr",
        manifest: {
          pages: [{ id: "settings", title: "Settings", sections: [] }],
          setup: { steps: [{ id: "install", kind: "setupScript", label: "Install", value: "setup.sh" }] },
        },
        labels: { layoutDirection: "ltr", viewerStrings: strings },
      },
    })
  );
  await page.route("**/api/viewer/close", (route) => route.fulfill({ json: {} }));
  // Use real viewer UI; only the genomic rendering dependency is replaced.
  await page.addInitScript(() => {
    globalThis.igv = {
      createBrowser: async () => ({
        genome: {},
        trackViews: [],
        on() {},
        search: async () => true,
        loadTrack: async (config) => ({
          ...config,
          alignmentTrack: { getClickedObject() {}, popupData() {} },
          coverageTrack: { getClickedObject() {} },
        }),
        removeTrack() {},
      }),
      removeBrowser() {},
    };
  });
  await page.route(/\/viewer(?:\/context)?$/, (route) =>
    route.fulfill({
      contentType: "text/html",
      body: '<main id="genome-viewer"></main><script type="module" src="/web/src/client/genome-viewer.js"></script>',
    })
  );
  await page.route(/\/(web|shared)\/.*\.js$/, async (route) =>
    route.fulfill({
      contentType: "text/javascript",
      body: await readFile(path.join(client.root, new URL(route.request().url()).pathname), "utf8"),
    })
  );
  return { page, origin, catalogues };
}

for (const outcome of ["ok", "failed", "cancel", "refresh-failed"]) {
  test(
    `#3007 real CoreSetup refreshes repair after ${outcome} without hiding progress`,
    { timeout: 30000 },
    async (t) => {
      const { page, origin, catalogues } = await fixture(t);
      let repaired = false;
      await page.route("**/api/next/setup", (route) =>
        route.fulfill(
          repaired && outcome === "refresh-failed"
            ? { status: 503 }
            : {
                json: {
                  revision: 1,
                  steps: [{ id: "install", label: "Install" }],
                  lastRun: "ok",
                  cliRuntimeReady: repaired,
                  ...(!repaired ? repair : {}),
                },
              }
        )
      );
      const started = Promise.withResolvers();
      const finish = Promise.withResolvers();
      t.after(() => finish.resolve());
      await page.route("**/api/setup/stream", async (route) => {
        repaired = true;
        started.resolve();
        await finish.promise;
        if (outcome === "cancel") return route.abort().catch(() => {});
        return route
          .fulfill({
            contentType: "application/x-ndjson",
            body:
              JSON.stringify({
                type: "complete",
                result: {
                  status: outcome === "refresh-failed" ? "ok" : outcome,
                  error: outcome === "failed" ? "Fixture failure" : undefined,
                },
              }) + "\n",
          })
          .catch(() => {});
      });
      await page.goto(`${origin}/fixture`);
      const message = catalogues.fr["app.nextSetup.failed"];
      await page.getByText(message, { exact: true }).waitFor();
      await page.locator(".utility-actions button").click();
      await started.promise;
      assert.equal(await page.getByText(message, { exact: true }).isVisible(), false);
      const refreshed = page.waitForResponse((r) => r.url().endsWith("/api/next/setup"));
      if (outcome === "cancel") await page.locator(".utility-actions button").click();
      finish.resolve();
      await refreshed;
      if (outcome !== "refresh-failed") assert.equal(await page.getByText(message, { exact: true }).count(), 0);
      else assert.equal(await page.getByText(catalogues.fr["app.nextSetup.setupFailed"], { exact: true }).count(), 0);
      if (outcome === "failed") await page.getByRole("alert").filter({ hasText: "Fixture failure" }).waitFor();
    }
  );
}

for (const ui of ["classic", "classic-embedded", "classic-gene", "next"]) {
  for (const action of ["open", "add-track"]) {
    test(`#3007 ${ui} viewer ${action} shows localized Setup repair and a link`, { timeout: 30000 }, async (t) => {
      const { page, origin, catalogues } = await fixture(t);
      await page.route(/\/api\/viewer\/(open|open-context)$/, (route) =>
        route.fulfill(
          action === "open"
            ? new URL(route.request().url()).pathname.endsWith("open-context")
              ? { status: 503, json: { error: { code: "setup_required", message: repair.cliRuntimeError } } }
              : rejected
            : { json: session }
        )
      );
      await page.route("**/api/viewer/add-track", (route) => route.fulfill(rejected));
      await page.route("**/api/viewer/library-tracks", (route) =>
        route.fulfill({
          json: {
            groups: [
              {
                id: "person",
                label: "Person",
                tracks: [{ name: "second.bam", path: "/second.bam", kind: "bam", status: "ready" }],
              },
            ],
          },
        })
      );
      if (ui === "classic-embedded" || ui === "classic-gene") {
        await page.route(`${origin}/classic-embedded`, (route) =>
          route.fulfill({
            contentType: "text/html",
            body: `<div id="app"><button>Viewer</button></div><script type="module">
          import { api } from "/web/src/client/api.js";
          import { state } from "/web/src/client/state.js";
          import { openGenePage, openGenomeViewer } from "/web/src/client/feature-modules.js";
          import { setRender } from "/web/src/client/rerender.js";
          import { renderSetupStatusSection } from "/web/src/client/view/settings.js";
          const bundle = await api("/api/manifest");
          state.manifest = bundle.manifest;
          state.labels = bundle.labels;
          state.networkSettings = { mode: "full", consent: "accepted", detectedCost: "unconstrained", allowUpdateChecks: false };
          setRender(() => { document.querySelector("#app").innerHTML = renderSetupStatusSection(); });
          const opener = document.querySelector("button");
          if (${JSON.stringify(ui)} === "classic-gene") await openGenePage(opener);
          const host = document.querySelector(".gene-page-shell");
          await openGenomeViewer("fr", bundle.labels, opener, "/sample.bam", "", host ? { host } : {});
        </script>`,
          })
        );
        await page.goto(`${origin}/classic-embedded`);
      } else if (ui === "classic") {
        await page.goto(`${origin}/viewer`);
        await page.locator('[name="library-path"]').fill("/sample.bam");
        await page.locator("[data-library] button[type=submit]").click();
      } else await page.goto(`${origin}/fixture?viewer`);
      let surface = ui === "classic-embedded" || ui === "classic-gene" ? page.frameLocator("iframe") : page;
      if (action === "add-track") {
        if (ui === "next") surface = page.frameLocator("iframe");
        await surface.locator("[data-add-track]").click();
        await surface.locator('[data-pick-track="/second.bam"]').click();
      }
      const message = catalogues.fr["app.nextSetup.failed"];
      await surface.getByText(message, { exact: false }).waitFor();
      const link = surface.getByRole("link", {
        name: catalogues.fr[ui === "next" && action === "open" ? "next.settings.setupLink" : "app.setup.status.title"],
        exact: true,
      });
      await link.waitFor();
      assert.match(await link.getAttribute("href"), /setup/);
      assert.equal(await surface.getByText(repair.cliRuntimeError, { exact: true }).count(), 0);
      await link.click();
      if (ui === "classic-embedded" || ui === "classic-gene") {
        await page.locator("iframe").waitFor({ state: "detached" });
        await page.locator(".gene-page-shell").waitFor({ state: "detached" });
        assert.equal(await page.locator("#app").isVisible(), true);
        assert.equal(
          await page.locator("[data-run-setup]").evaluate((button) => button === document.activeElement),
          true
        );
        assert.equal(
          await page.evaluate(async () => (await import("/web/src/client/state.js")).state.activePageID),
          "settings"
        );
      } else await page.waitForURL(ui === "next" ? "**/next/setup" : "**/classic/?setup=1");
    });
  }
}

test("#3007 real FailureNotice links Setup with localized advice", { timeout: 30000 }, async (t) => {
  const { page, origin, catalogues } = await fixture(t);
  let iconRequests = 0;
  page.on("request", (request) => {
    if (request.url().includes("/@lucide/svelte/")) iconRequests += 1;
  });
  await page.goto(`${origin}/fixture?failure`);
  assert.ok(iconRequests < 200, `The fixture loaded ${iconRequests} icon modules`);
  await page.getByText(catalogues.fr["app.nextSetup.failed"], { exact: true }).waitFor();
  assert.equal(
    await page.getByRole("link", { name: catalogues.fr["next.settings.setupLink"], exact: true }).getAttribute("href"),
    "/next/setup"
  );
});
