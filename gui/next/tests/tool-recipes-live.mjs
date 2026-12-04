import assert from "node:assert/strict";
import test from "node:test";
import { catalog } from "../src/tools/catalog.ts";
import { recipeFor, scoresOp } from "../src/tools/recipes.ts";

// Run against an isolated installed host: node gui/next/tests/tool-recipes-live.mjs http://127.0.0.1:8805
test("every Tools recipe uses fields and choices from its live operation", async () => {
  const origin = new URL(process.argv[2]);
  assert.ok(origin.protocol === "http:" && origin.hostname === "127.0.0.1", "Use an isolated loopback desktop host");
  const index = await fetch(new URL("/next/", origin), { redirect: "error" });
  assert.ok(index.ok);
  const token = (await index.text()).match(/<meta name="gfc-api-token" content="([^"]+)"/)?.[1];
  assert.ok(token);
  for (const { slug, ops } of catalog) {
    for (const op of slug === "scores" ? [scoresOp, ...ops] : ops) {
      const recipe = recipeFor(op, slug);
      assert.ok(recipe, `${slug} / ${op} has no presentation recipe`);
      const path = `/v1/ops/${op}`;
      const response = await fetch(new URL(path, origin), { headers: { "x-gfc-token": token }, redirect: "error" });
      assert.ok(response.ok, `${path}: HTTP ${response.status}`);
      const { params } = await response.json();
      if (recipe.dryRun) assert.equal(params.properties.dry_run?.type, "boolean", `${op} dry run is unavailable`);
      for (const role of Object.keys(recipe.sourceRoles ?? {}))
        assert.equal(params.properties[role]?.format, "path", `${op}.${role} is not a supported role input`);
      const names = new Set();
      for (const row of recipe.rows) {
        const name = typeof row === "string" ? row : row.name;
        const schema = params.properties[name];
        assert.ok(schema, `${op}.${name} is not in the live schema`);
        assert.ok(!names.has(name), `${op}.${name} is listed twice`);
        names.add(name);
        const enumValues = schema.enum ?? schema.items?.enum;
        if (typeof row !== "string" && enumValues) {
          for (const choice of row.choices ?? []) {
            assert.ok(enumValues.includes(choice.value), `${op}.${name}: ${choice.value} unavailable`);
          }
        }
      }
    }
  }
});
