import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";
import { loadCatalogues } from "../scripts/locale-catalogues.mjs";

test("Person tasks leave active realignment to the progress banner without advertising blocked tasks", async (t) => {
  const server = await createServer({
    server: { middlewareMode: true, watch: null },
    appType: "custom",
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  t.after(() => server.close());
  const { installCatalogues } = await server.ssrLoadModule("/src/locale.ts");
  installCatalogues(await loadCatalogues());
  const { render } = await server.ssrLoadModule("svelte/server");
  const { default: PersonTasks } = await server.ssrLoadModule("/src/routes/library/PersonTasks.svelte");
  const file = {
    id: "original",
    name: "original.bam",
    path: "/fixtures/original.bam",
    tag: "BAM",
    build: "GRCh37",
    status: "needs_fix",
    readiness: { coordinate_sorted: false },
  };
  const props = {
    person: { id: "sample", name: "Sample", files: [file] },
    inventory: [file],
    sources: [],
    jobs: new Map(),
  };
  const { body: blocked } = render(PersonTasks, { props });
  assert.match(blocked, /After the fix/);
  assert.match(blocked, /class="sheet sheet-rows person-options\b/);
  const { body: realigning } = render(PersonTasks, {
    props: { ...props, transition: { id: "active-realignment", op: "reads/realign", status: "running" } },
  });
  assert.doesNotMatch(realigning, /\/next\/jobs\/active-realignment|After the fix/);
  assert.doesNotMatch(realigning, /<h2\b|class="sheet sheet-rows person-options\b/);
  assert.match(realigning, /<a class="person-more\b/);
});
