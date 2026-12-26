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

test("#2287: navigation, workspace, setup and starter-reference names are user-facing in all locales", async (t) => {
  const { activeLocale, message, setLocale } = await import("../src/locale.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));

  setLocale("en");
  assert.equal(message("next.shell.allTools"), "Tasks");
  assert.equal(message("next.shell.programTools"), "Installed programs");
  assert.equal(message("next.settings.toolsHelp"), "Required and optional programs used for analyses.");
  assert.equal(message("next.settings.workspace"), "Your files folder");
  assert.equal(message("next.settings.bundle"), "App data folder");
  assert.equal(message("next.settings.next"), "New interface");
  assert.equal(message("next.references.bootstrap"), "Starter reference files");
  assert.equal(message("app.nextSetup.coreRuntime"), "Bundled programs");
  assert.equal(message("next.shell.reportIssue"), "Report issue");

  const sidebarKeys = [
    "next.shell.library",
    "next.shell.add",
    "next.shell.jobs",
    "next.shell.allTools",
    "next.access.viewer.title",
    "next.shell.referenceGenomes",
    "next.shell.references",
    "next.shell.programTools",
    "next.shell.learn",
    "next.shell.reportIssue",
    "next.shell.settings",
    "next.shell.switchClassic",
  ];
  const noSlugs = [
    "next.settings.outputHelp",
    "next.settings.setupStorageHelp",
    "next.context.conversionDefault",
    "next.ui.guided.ancestry.each-job-saves-to-a-new",
    "next.ui.guided.convert.each-run-gets-its-own-folder",
  ];
  const localizedKeys = [
    "next.shell.allTools",
    "next.shell.programTools",
    "next.settings.workspace",
    "next.settings.next",
    "next.references.bootstrap",
    "app.nextSetup.coreRuntime",
    "next.shell.reportIssue",
  ];
  const noStaleAnalysisTools = [
    "next.jobs.failure.analysisTools",
    "next.jobs.failure.tools",
    "next.jobs.failure.toolsHelp",
    "next.jobs.failure.toolsNamed",
    "next.jobs.task.depsCheck",
    "next.jobs.task.depsList",
    "next.access.viewer.problems.headerToolMissing",
  ];
  for (const [locale, tasks, jobs] of [
    ["en", "Tasks", "Jobs"],
    ["de", "Aufgaben", "Aufträge"],
    ["fr", "Tâches", "Travaux"],
    ["pt-BR", "Tarefas", "Trabalhos"],
  ] as const) {
    setLocale(locale);
    assert.equal(message("next.shell.allTools"), tasks);
    assert.equal(message("next.shell.jobs"), jobs);
    assert.equal(message("next.jobs.jobs"), jobs);
    const seenSidebar = new Map<string, string>();
    for (const key of sidebarKeys) {
      const label = message(key).trim().toLocaleLowerCase(locale);
      const duplicate = seenSidebar.get(label);
      assert.equal(
        duplicate,
        undefined,
        `${locale}: sidebar entries ${duplicate} and ${key} share label "${message(key)}"`
      );
      seenSidebar.set(label, key);
    }
    for (const key of noSlugs) {
      const value = message(key);
      assert.doesNotMatch(value, /\bwgse\/|\bWGSEv6\b/i, `${locale}:${key} leaks a folder slug: ${value}`);
    }
    for (const key of localizedKeys) {
      const value = message(key);
      assert.notEqual(value, key);
      assert.doesNotMatch(value, /Users workspace|Bundle workspace|Bootstrap support|Desktop runtime/i);
    }
    for (const key of noStaleAnalysisTools) {
      const value = message(key);
      assert.doesNotMatch(
        value,
        /analysis tools?|Analysewerkzeug|outils?\s+d[’']analyse|ferramentas?\s+de\s+análise|→/i,
        `${locale}:${key} leaks stale analysis-tools copy: ${value}`
      );
    }
  }
  setLocale("fr");
  assert.equal(message("next.jobs.failure.analysisTools"), "Ouvrir les programmes installés");
  assert.equal(message("next.shell.reportIssue"), "Signaler un problème");
  assert.equal(message("next.references.jobs"), "Ouvrir les travaux");
});

test("#2283: action labels omit offline across locales while Library privacy and network consent remain", async (t) => {
  const { activeLocale, message, setLocale } = await import("../src/locale.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const actionKeys = [
    "next.jobs.startOver",
    "next.jobs.resume",
    "next.jobs.retryAfterDownload",
    "next.ui.jobs.alternateOutput.start-offline-in-this-folder",
    "next.references.verified",
    "next.data.recipe.automatic-offline",
  ];
  const offlineTerm = /\b(offline|hors ligne|hors connexion|desligado)\b/i;
  for (const locale of ["en", "de", "fr", "pt-BR"] as const) {
    setLocale(locale);
    for (const key of actionKeys) {
      const value = message(key);
      assert.notEqual(value, key);
      assert.doesNotMatch(value, offlineTerm, `${locale} ${key} should not mention offline: ${value}`);
    }
  }
  setLocale("en");
  assert.equal(message("next.jobs.startOver"), "Run again");
  assert.equal(message("next.jobs.resume"), "Resume");
  assert.equal(message("next.references.verified"), "Verified");
  assert.equal(message("next.settings.stayOffline"), "Stay offline");
  assert.match(message("next.shell.libraryHelp"), /nothing is copied or uploaded/i);
  assert.match(message("next.data.recipe.per-run-lookups-are-unavailable-in"), /without network access/i);
});

test("lazy locale loader loads non-English catalogues once and falls back cleanly on error", async (t) => {
  const {
    activeLocale,
    ensureLocaleLoaded,
    installCatalogues,
    message,
    registerCatalogueLoaders,
    setLocale,
    snapshotCatalogues,
  } = await import("../src/locale.ts");
  const full = snapshotCatalogues();
  const previous = activeLocale();
  t.after(() => {
    registerCatalogueLoaders({});
    if (full) installCatalogues(full);
    setLocale(previous);
  });

  installCatalogues({ en: { "test.hello": "Hello" } });
  let deLoads = 0;
  registerCatalogueLoaders({
    de: () => {
      deLoads += 1;
      return Promise.resolve({ default: { "test.hello": "Hallo" } });
    },
    fr: () => Promise.reject(new Error("chunk unavailable")),
  });

  setLocale("de");
  await Promise.all([ensureLocaleLoaded("de"), ensureLocaleLoaded("de")]);
  assert.equal(deLoads, 1, "concurrent locale loads must be deduplicated");
  assert.equal(message("test.hello"), "Hallo");

  setLocale("fr");
  await ensureLocaleLoaded("fr");
  assert.equal(message("test.hello"), "Hello", "failed chunk load falls back to English");
});

test("#2896: sorted-copy size guidance is localized for Library and estimate diagnostics", async (t) => {
  const { activeLocale, message, setLocale } = await import("../src/locale.ts");
  const { diagnosticAdvice } = await import("../src/jobs/failure-advice.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  const reason =
    "This file or its sorted copy is larger than 3 MiB. The sorted copy can't be checked for changes, so it isn't counted as covering this file.";
  for (const locale of ["en", "de", "fr", "pt-BR"] as const) {
    setLocale(locale);
    const expected = message("next.jobs.failure.sortedCopyTooLarge");
    assert.notEqual(expected, "next.jobs.failure.sortedCopyTooLarge");
    if (locale !== "en") assert.notEqual(expected, reason);
    assert.equal(diagnosticAdvice({ message: reason })?.title, expected);
    assert.equal(diagnosticAdvice({ code: "variant_not_indexable", message: reason })?.title, expected);
  }
});

test("#3066: an outdated CLI in the genome viewer points to Setup in every language", async (t) => {
  const { activeLocale, setLocale } = await import("../src/locale.ts");
  const { accessText } = await import("../src/routes/access/text.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  for (const [locale, setup] of [
    ["en", "Run Setup to update"],
    ["de", "Einrichtung"],
    ["fr", "configuration"],
    ["pt-BR", "Configuração"],
  ] as const) {
    setLocale(locale);
    const shown = accessText.viewer.problems.cliUpdateRequired;
    assert.ok(shown.includes(setup) && shown.includes("ARM64"), `${locale}: ${shown}`);
  }
});

test("#2785: task, export, source and form messages follow the selected language", async (t) => {
  const { activeLocale, setLocale } = await import("../src/locale.ts");
  const { statusText } = await import("../src/guided/convert-jobs.ts");
  const { exportDestination } = await import("../src/guided/export-destinations.ts");
  const { lineageOptions } = await import("../src/guided/ancestry.ts");
  const { datasetMetadata } = await import("../src/references/data-metadata.ts");
  const { peopleFor, sourceRule } = await import("../src/tools/multi-sources.ts");
  const { collectParams } = await import("../src/tools/schema.ts");
  const previous = activeLocale();
  t.after(() => setLocale(previous));

  const schema = {
    type: "object",
    required: ["ref"],
    properties: {
      ref: { type: "string", format: "path" },
      inputs: { type: "array", items: { type: "string", format: "path" } },
    },
  } as const;
  const rule = sourceRule("reads/merge", schema as never);
  assert.ok(rule);
  const library = { people: [{ id: "ada", name: "Ada", files: [{ id: "kit", tag: "RAW", path: "/ada.txt" }] }] };
  const read = () => ({
    status: statusText("running"),
    destination: exportDestination({ role: "vendor_kit", format: "ancestry_v2ab" } as never),
    lines: lineageOptions.map(({ title }) => title),
    version: datasetMetadata("clinvar").version,
    reason: peopleFor(rule, library as never)[0]?.reason,
    error: collectParams(schema as never, {}).errors.ref,
  });

  setLocale("en");
  assert.deepEqual(read(), {
    status: "Running",
    destination: {
      name: "AncestryDNA format",
      format: "AncestryDNA v2",
      steps: [
        "Select this file in a third-party tool that explicitly accepts this AncestryDNA format.",
        "This is a compatible file layout, not a way to upload results to AncestryDNA.",
      ],
    },
    lines: ["Paternal line", "Maternal line"],
    version: "Latest (NCBI)",
    reason: "No compatible file. This tool needs a coordinate-sorted BAM or CRAM.",
    error: "Enter reference.",
  });

  setLocale("de");
  const german = read();
  assert.equal(german.status, "Läuft");
  assert.equal(german.destination?.name, "AncestryDNA-Format");
  assert.match(german.destination?.steps?.[1] ?? "", /^Dies ist ein kompatibles Dateilayout/);
  assert.deepEqual(german.lines, ["Väterliche Linie", "Mütterliche Linie"]);
  assert.equal(german.version, "Neueste (NCBI)");
  assert.equal(
    german.reason,
    "Keine kompatible Datei. Dieses Tool benötigt: eine nach Koordinaten sortierte BAM- oder CRAM-Datei."
  );
  assert.match(german.error ?? "", /^Eingabe erforderlich: [A-ZÄÖÜ]/, "German nouns keep their capital");
});
