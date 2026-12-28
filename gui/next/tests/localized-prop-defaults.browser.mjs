import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { parse } from "smol-toml";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const catalogue = (locale) =>
  parse(readFileSync(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url), "utf8"));

const diagramText =
  "title dna dna-note library-prep fragments fragments-note sequencing sequencer sequencer-note basecalling reads reads-note alignment aligned aligned-note variant-calling variants variants-note"
    .split(" ")
    .map((name) => `next.ui.routes.sequencing.overview-${name}`);

// Each case omits the label or title, so the component supplies its own. The Learn diagram has only its own text.
const defaults = {
  "source-field": ["label", ["next.context.madeFrom"]],
  "source-summary": [".guided-source-name > span:first-child", ["next.context.madeFrom"]],
  "setup-log": ["summary", ["app.nextSetup.progressLog"]],
  "allow-folder": ["button", ["next.settings.allowAnotherFolder"]],
  "workspace-move": [".utility-actions button", ["next.settings.move"]],
  download: ["h2, .job-dialog-actions button:last-child", ["next.jobs.downloadTitle", "next.jobs.allowDownload"]],
  "analysis-download": [
    "h2, .job-dialog-actions button:last-child",
    ["next.jobs.reviewDownloadRetry", "next.jobs.allowAnalysisDownload"],
  ],
  "learn-diagram": ["svg > text", [...diagramText, ...diagramText]],
};

test("#2785: default labels follow a language change while the component stays open", async (t) => {
  const url = await startPreview(t, [], {}, { dev: true });
  const page = await (await launchBrowser(t)).newPage();
  t.after(() => page.close());
  await page.goto(`${url}/next/`);
  await page.locator('#app[data-state="ready"]').waitFor();
  await page.evaluate(
    async (fixtureUrl) => {
      const { ensureCatalogueSection } = await import("/next/src/locale.ts");
      await ensureCatalogueSection("learn");
      const source = await fetch("/next/src/main.ts").then((response) => response.text());
      const svelteUrl = source.match(/from\s+"([^"]*svelte[^"]*)"/)?.[1];
      if (!svelteUrl) throw new Error("Could not resolve Vite's Svelte module");
      const [{ mount }, { default: Fixture }] = await Promise.all([import(svelteUrl), import(fixtureUrl)]);
      const target = document.createElement("div");
      target.id = "prop-defaults";
      document.body.append(target);
      mount(Fixture, { target });
    },
    `/next/@fs${new URL("./fixtures/LocalizedPropDefaults.svelte", import.meta.url).pathname}`
  );

  const shown = async () =>
    Object.fromEntries(
      await Promise.all(
        Object.entries(defaults).map(async ([name, [selector]]) => [
          name,
          (await page.locator(`#prop-defaults [data-case="${name}"]`).locator(selector).allTextContents()).map((text) =>
            text.trim()
          ),
        ])
      )
    );
  const expected = (locale) => {
    const strings = catalogue(locale);
    return Object.fromEntries(Object.entries(defaults).map(([name, [, keys]]) => [name, keys.map((k) => strings[k])]));
  };
  const switchTo = (locale) =>
    page.evaluate(async (next) => {
      const { ensureLocaleLoaded, setLocale } = await import("/next/src/locale.ts");
      await ensureLocaleLoaded(next);
      setLocale(next);
      await new Promise((resolve) => globalThis.requestAnimationFrame(resolve));
    }, locale);

  assert.deepEqual(await shown(), expected("en"));
  await switchTo("de");
  assert.deepEqual(await shown(), expected("de"));
  await switchTo("en");
  assert.deepEqual(await shown(), expected("en"));
  const explicit = page.locator('#prop-defaults [data-case="explicit"] .guided-source-name > span:first-child');
  assert.equal(await explicit.textContent(), "Fixture label", "a label from the caller wins");
});
