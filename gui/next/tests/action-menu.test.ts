import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { compile } from "svelte/compiler";
import { message } from "../src/locale.ts";

test("ActionMenu compiles with menu semantics and reuses the file dropdown styles", () => {
  const source = readFileSync(new URL("../src/components/ActionMenu.svelte", import.meta.url), "utf8");
  const result = compile(source, { filename: "ActionMenu.svelte", generate: "server" });
  assert.deepEqual(result.warnings, []);
  assert.match(result.js.code, /aria-haspopup="menu"/);
  assert.match(result.js.code, /role="menu"/);
  assert.match(result.js.code, /file-overflow-menu/);
});

test("PersonPage photo menu keeps translated photo action labels", () => {
  assert.equal(message("next.personPhoto.edit"), "Edit photo…");
  assert.equal(message("next.personPhoto.choose"), "Choose photo…");
  assert.equal(message("next.personPhoto.adjust"), "Adjust photo");
  assert.equal(message("next.personPhoto.remove"), "Remove photo");
});

test("PersonSex menu keeps translated detection and correction action labels", () => {
  assert.equal(message("next.ui.routes.personSex.adjust-sample-sex"), "Adjust sample sex…");
  assert.equal(message("next.ui.routes.personSex.redetermine-sample-sex"), "Redetermine sample sex");
  assert.equal(message("next.ui.routes.personSex.correct-sample-sex"), "Correct sample sex");
});

test("PersonSex compiles without the duplicate per-file sex evidence disclosure", () => {
  const source = readFileSync(new URL("../src/routes/library/PersonSex.svelte", import.meta.url), "utf8");
  const result = compile(source, { filename: "PersonSex.svelte", generate: "server" });
  assert.deepEqual(result.warnings, []);
  assert.doesNotMatch(result.js.code, /person-sex-details|sex-evidence-by-file/);
  assert.match(result.js.code, /person-sex-value/);
  assert.match(result.js.code, /person-sex-source-wrap/);
});
