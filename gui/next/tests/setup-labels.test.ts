import assert from "node:assert/strict";
import test from "node:test";
import { activeLocale, setLocale, type Locale } from "../src/locale.ts";
import { setupPersistenceError } from "../src/settings/setup-labels.ts";

const expected: Record<Locale, [string, string]> = {
  en: ["The active app changed. Open Setup again.", "The app changed in another window — reload to continue."],
  de: [
    "Die aktive App hat gewechselt. Öffnen Sie die Einrichtung erneut.",
    "Die App hat sich in einem anderen Fenster geändert — zum Fortfahren neu laden.",
  ],
  fr: [
    "L’application active a changé. Ouvrez à nouveau la configuration.",
    "L’application a changé dans une autre fenêtre — rechargez pour continuer.",
  ],
  "pt-BR": [
    "O aplicativo ativo mudou. Abra a configuração novamente.",
    "O aplicativo mudou em outra janela — recarregue para continuar.",
  ],
};

for (const locale of Object.keys(expected) as Locale[]) {
  test(`setup persistence keys use translated labels in ${locale}`, (t) => {
    const previous = activeLocale();
    t.after(() => setLocale(previous));
    setLocale(locale);
    assert.deepEqual(
      [setupPersistenceError("setupBundleChanged"), setupPersistenceError("bundleStateStale")],
      expected[locale]
    );
  });
}

test("setup persistence errors preserve readable and unknown messages", () => {
  assert.equal(setupPersistenceError(undefined), "");
  assert.equal(setupPersistenceError("Could not access bundle state file."), "Could not access bundle state file.");
  assert.equal(setupPersistenceError("newServerError"), "newServerError");
});
