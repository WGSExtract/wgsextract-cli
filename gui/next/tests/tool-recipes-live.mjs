import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import test from "node:test";
import { catalog } from "../src/tools/catalog.ts";
import { recipeFor, resolveRows, scoresOp } from "../src/tools/recipes.ts";
import { fieldType } from "../src/tools/schema.ts";

const caveat = /\b(?:can change|restrict(?:s|ed|ing)?|also writ(?:e|es|ing)|overrid(?:e|es|ing)|deprecated|ignored)\b/i;

// Use the CLI interpreter, and optionally pass an isolated desktop URL to check its wire schema too.
const cli = `
import json
import sys
sys.path.insert(0, "src")
from wgsextract_cli.api._specs.extract import REGION_FORMATS
from wgsextract_cli.api.vcf_specs.calling import CALL_TYPES
from wgsextract_cli.commands.vcf.chain import _VCF_STEPS
from wgsextract_cli.core.gene_lists import builtin_ids
from wgsextract_cli.core.microarray.aadr import aadr_panel
from wgsextract_cli.core.microarray.formats import FORMAT_ALIASES, resolve_format_key
from wgsextract_cli.core.pgs import CURATED
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.server.operations import operations

def microarray_formats(candidates):
    for candidate in candidates:
        try:
            if aadr_panel(candidate) is None:
                resolve_format_key(candidate)
        except UsageError:
            continue
        yield candidate

requested = json.load(sys.stdin)
tokens = {
    "extract/region.formats": REGION_FORMATS,
    "microarray.formats": list(microarray_formats(set(FORMAT_ALIASES) | set(requested))),
    "report.gene_list": list(builtin_ids()),
    "score/pgs.trait": list(CURATED),
    "vcf/call.types": CALL_TYPES,
    "vcf/chain-annotate.annotations": [*_VCF_STEPS, "vep", "gtex"],
}
print(json.dumps({
    "operations": {key: value.describe_http(False) for key, value in operations().items()},
    "tokens": tokens,
}))
`;

async function desktopSchemas(url) {
  const origin = new URL(url);
  assert.ok(origin.protocol === "http:" && origin.hostname === "127.0.0.1", "Use an isolated loopback desktop host");
  const index = await fetch(new URL("/next/", origin), { redirect: "error" });
  assert.ok(index.ok);
  const token = (await index.text()).match(/<meta name="gfc-api-token" content="([^"]+)"/)?.[1];
  assert.ok(token);
  return async (op) => {
    const path = `/v1/ops/${op}`;
    const response = await fetch(new URL(path, origin), { headers: { "x-gfc-token": token }, redirect: "error" });
    assert.ok(response.ok, `${path}: HTTP ${response.status}`);
    return response.json();
  };
}

test("every Tools recipe uses the CLI’s schema, field types and accepted choices", async () => {
  const formats = recipeFor("microarray", "microarray")?.rows.find((row) => typeof row !== "string" && row.name === "formats");
  const { operations, tokens } = JSON.parse(execFileSync(process.argv[2] ?? "python3", ["-c", cli], {
    cwd: new URL("../../../", import.meta.url), encoding: "utf8", maxBuffer: 8 * 1024 * 1024,
    input: JSON.stringify(typeof formats === "object" ? formats.choices.map(({ value }) => value) : []),
  }));
  const describe = process.argv[3] ? await desktopSchemas(process.argv[3]) : (op) => operations[op];
  for (const { slug, ops } of catalog) {
    for (const op of slug === "scores" ? [scoresOp, ...ops] : ops) {
      const recipe = recipeFor(op, slug);
      assert.ok(recipe, `${slug} / ${op} has no presentation recipe`);
      assert.ok(recipe.summary.trim(), `${op} has no plain-language summary`);
      const { params } = await describe(op);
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
      }
      for (const { name, schema, presentation, advanced } of resolveRows(params, recipe, op)) {
        const key = `${op}.${name}`;
        if (presentation?.label && caveat.test(`${schema.description ?? ""} ${schema["x-ui-help"] ?? ""}`))
          assert.ok(presentation.help?.trim(), `${key} needs recipe help that preserves the schema caveat`);
        if (advanced) continue;
        assert.ok(presentation?.label, `${key} needs a main-row label`);
        if (presentation.control === "switch") assert.equal(fieldType(schema), "boolean", key);
        if (presentation.control === "segments") {
          assert.equal(fieldType(schema), "string", key);
          assert.ok(schema.enum?.length, `${key} needs an enum for its segments`);
        }
        const allowed = schema.enum ?? schema.items?.enum ?? tokens[key];
        const choices = [...(presentation.choices ?? []), ...(presentation.finalExport ? [presentation.finalExport] : [])];
        for (const choice of choices) assert.ok(allowed?.includes(choice.value), `${key}: ${choice.value} unavailable`);
      }
    }
  }
});
