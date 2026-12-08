import assert from "node:assert/strict";
import test from "node:test";
import { systemLocale, translate, translatePlural, type Catalogues } from "../src/locale.ts";

test("system language uses the first supported preference, including regional variants", () => {
  assert.equal(systemLocale(["ja-JP", "de-CH", "fr"]), "de");
  assert.equal(systemLocale(["pt-PT", "en-US"]), "pt-BR");
  assert.equal(systemLocale(["ja-JP"]), "en");
});

const keys = { one: "files.one", other: "files.other" };
const tables: Catalogues = {
  en: { "files.one": "%{count} file", "files.other": "%{count} files", path: "Open %{path}" },
  de: { "files.one": "%{count} Datei", "files.other": "%{count} Dateien" },
  fr: { "files.one": "%{count} fichier", "files.other": "%{count} fichiers" },
  "pt-BR": {},
};

test("a missing translation falls back per message and keeps interpolation literal", () => {
  assert.equal(translate(tables, "de", "path", { path: "$& %{count}" }), "Open $& %{count}");
});

test("plural selection and number formatting use the active locale, including zero and fallback", () => {
  assert.equal(translatePlural(tables, "de", keys, 1234), "1.234 Dateien");
  assert.equal(translatePlural(tables, "fr", keys, 0), "0 fichier");
  assert.equal(translatePlural(tables, "pt-BR", keys, 0), "0 files");
});

test("#2009 review: result fallback values follow the selected language", async (t) => {
  const { activeLocale, setLocale } = await import("../src/locale.ts");
  const { formatValue } = await import("../src/tools/result-values.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("de");
  assert.deepEqual(
    [formatValue(null), formatValue(true), formatValue(false), formatValue({})],
    ["Unbekannt", "Ja", "Nein", "Nicht angegeben"]
  );
});

test("#2009 review: the Y haplogroup recipe's action and output follow the selected language", async (t) => {
  const { activeLocale, setLocale } = await import("../src/locale.ts");
  const { yHaplogroupRecipe } = await import("../src/tools/lineage-recipes.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("fr");
  assert.deepEqual(
    [yHaplogroupRecipe.action, yHaplogroupRecipe.output],
    ["Trouver l’haplogroupe Y", "Éléments sur l’haplogroupe paternel"]
  );
});

test("#2281 review: alternate-output, convert-job and disconnected messages follow the selected language", async (t) => {
  const { activeLocale, message, setLocale } = await import("../src/locale.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const keysToCheck = [
    "next.ui.jobs.alternateOutput.input-checks-passed-paths-are-checked",
    "next.ui.jobs.alternateOutput.found-a-different-job-instead",
    "next.ui.jobs.alternateOutput.this-job-wasn-t-recorded",
    "next.ui.guided.convertJob.this-job-isn-t-available-here",
    "next.jobs.disconnected",
    "next.shell.disconnected",
  ];
  setLocale("en");
  const english = keysToCheck.map((key) => message(key));
  for (const [index, key] of keysToCheck.entries()) assert.notEqual(english[index], key);
  for (const locale of ["de", "fr", "pt-BR"] as const) {
    setLocale(locale);
    for (const [index, key] of keysToCheck.entries()) {
      const value = message(key);
      assert.notEqual(value, key);
      assert.notEqual(value, english[index]);
    }
  }
});
