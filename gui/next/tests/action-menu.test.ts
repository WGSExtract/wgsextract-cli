import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { compile } from "svelte/compiler";
import { activeLocale, message, setLocale, type Locale } from "../src/locale.ts";

test("ActionMenu compiles with menu semantics and reuses the file dropdown styles", () => {
  const source = readFileSync(new URL("../src/components/ActionMenu.svelte", import.meta.url), "utf8");
  const result = compile(source, { filename: "ActionMenu.svelte", generate: "server" });
  assert.deepEqual(result.warnings, []);
  assert.match(result.js.code, /aria-haspopup="menu"/);
  assert.match(result.js.code, /role="menu"/);
  assert.match(result.js.code, /file-overflow-menu/);
  assert.match(result.js.code, /aria-label/);
  assert.match(source, /iconOnly/);
  assert.match(result.js.code, /popover="manual"/);
});

test("Person settings keeps English name and photo action labels", () => {
  assert.equal(message("next.shell.personSettings"), "Person settings");
  assert.equal(message("next.shell.editPerson"), "Edit name and details…");
  assert.equal(message("next.personPhoto.choose"), "Choose photo…");
  assert.equal(message("next.personPhoto.adjust"), "Adjust photo");
  assert.equal(message("next.personPhoto.remove"), "Remove photo");
});

test("Person settings keeps English detection and correction action labels", () => {
  assert.equal(message("next.ui.routes.personSex.determine-sample-sex"), "Determine sample sex");
  assert.equal(message("next.ui.routes.personSex.redetermine-sample-sex"), "Redetermine sample sex");
  assert.equal(message("next.ui.routes.personSex.correct-sample-sex"), "Correct sample sex");
});

test("PersonSex correction labels use an action verb in German, French and Brazilian Portuguese", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const labels: [Locale, string, string][] = [
    ["de", "Personeneinstellungen", "Probengeschlecht korrigieren"],
    ["fr", "Paramètres de la personne", "Corriger le sexe de l’échantillon"],
    ["pt-BR", "Configurações da pessoa", "Corrigir sexo da amostra"],
  ];
  for (const [locale, settings, correct] of labels) {
    setLocale(locale);
    assert.equal(message("next.shell.personSettings"), settings, locale);
    assert.equal(message("next.ui.routes.personSex.correct-sample-sex"), correct, locale);
  }
});

test("PersonSex compiles without the duplicate per-file sex evidence disclosure", () => {
  const source = readFileSync(new URL("../src/routes/library/PersonSex.svelte", import.meta.url), "utf8");
  const result = compile(source, { filename: "PersonSex.svelte", generate: "server" });
  assert.deepEqual(result.warnings, []);
  assert.doesNotMatch(result.js.code, /person-sex-details|sex-evidence-by-file/);
  assert.match(result.js.code, /person-sex-value/);
  assert.match(result.js.code, /person-sex-source-wrap/);
});
