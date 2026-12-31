import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";
import { loadCatalogues } from "../scripts/locale-catalogues.mjs";

test("#2907 C16: ToolInstructions omits only a summary matching the displayed introduction in every locale", async (t) => {
  const server = await createServer({
    server: { middlewareMode: true, watch: null },
    appType: "custom",
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  t.after(() => server.close());
  const { installCatalogues, languages, setLocale } = await server.ssrLoadModule("/src/locale.ts");
  installCatalogues(await loadCatalogues());
  const { render } = await server.ssrLoadModule("svelte/server");
  const { recipeFor } = await server.ssrLoadModule("/src/tools/recipes.ts");
  const { default: ToolInstructions } = await server.ssrLoadModule("/src/tools/ToolInstructions.svelte");
  for (const locale of Object.keys(languages)) {
    setLocale(locale);
    const recipe = recipeFor("report/hirisplex-s", "hirisplex-s");
    assert.ok(recipe?.summary, `${locale}: the standalone summary remains defined`);
    for (const displayedIntroduction of [undefined, "A different page introduction", recipe.summary]) {
      const { body } = render(ToolInstructions, { props: { slug: "hirisplex-s", recipe, displayedIntroduction } });
      assert.equal(body.includes(recipe.summary), displayedIntroduction !== recipe.summary, locale);
      assert.ok(body.includes(recipe.lesson), locale);
      assert.match(body, /<details class="tool-disclosure(?: [^"]*)?">/);
      assert.match(body, /href="\/next\/learn\/files"/);
    }
  }
});
