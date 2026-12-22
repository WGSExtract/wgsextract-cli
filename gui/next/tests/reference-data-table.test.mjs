import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";
import { loadCatalogues } from "../scripts/locale-catalogues.mjs";

test("ReferenceDataTable renders an empty collection, not a filter miss (#2907 A3)", async (t) => {
  const server = await createServer({
    server: { middlewareMode: true, watch: null },
    appType: "custom",
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  t.after(() => server.close());
  const { installCatalogues } = await server.ssrLoadModule("/src/locale.ts");
  installCatalogues(await loadCatalogues());
  const { render } = await server.ssrLoadModule("svelte/server");
  const { default: ReferenceDataTable } = await server.ssrLoadModule("/src/references/ReferenceDataTable.svelte");
  const { body } = render(ReferenceDataTable, {
    props: {
      inventory: {
        status: { referenceLibrary: { path: "/fixtures/ref", exists: true }, annotations: {} },
        downloadsAvailable: true,
      },
      rows: [],
      store: {},
      busy: false,
      review() {},
      changed() {},
      stopTransfer() {},
    },
  });
  assert.deepEqual(
    [...body.matchAll(/<p role="status"[^>]*>([^<]+)<\/p>/g)].map((match) => match[1]),
    ["No reference data listed."]
  );
  assert.equal(body.includes("No items match this filter."), false);
  assert.equal(body.includes("<table "), false);
});
