import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  CATALOGUE_SECTIONS,
  classifyCatalogueKey,
  emitCatalogueModule,
  loadLocaleCatalogue,
  loadLocaleSection,
} from "../scripts/locale-catalogues.mjs";
import {
  ensureCatalogueSection,
  ensureLocaleLoaded,
  installCatalogues,
  message,
  registerSectionLoaders,
  setLocale,
  snapshotCatalogues,
} from "../src/locale.ts";
import { makeLazy } from "../src/route-loaders.ts";

const SRC_ROOT = fileURLToPath(new URL("../src", import.meta.url));

function walkSourceFiles(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) walkSourceFiles(full, out);
    else if (name.endsWith(".ts") || name.endsWith(".svelte") || name.endsWith(".json")) out.push(full);
  }
  return out;
}

test("#2785: locale sections partition every supported catalogue completely and emit JSON.parse modules", async () => {
  for (const locale of ["en", "de", "fr", "pt-BR"]) {
    const full = await loadLocaleCatalogue(locale);
    const seen = new Set<string>();
    const counts: Record<string, number> = {};
    for (const section of CATALOGUE_SECTIONS) {
      const part = await loadLocaleSection(locale, section);
      counts[section] = Object.keys(part).length;
      for (const [key, value] of Object.entries(part)) {
        assert.equal(seen.has(key), false, `${locale}: duplicate key ${key} across sections`);
        assert.equal(full[key], value);
        seen.add(key);
      }
    }
    assert.equal(seen.size, Object.keys(full).length, `${locale}: section union must equal full catalogue`);
    assert.ok((counts.core ?? 0) > 0 && (counts.learn ?? 0) > 500 && (counts.tasks ?? 0) > 500);
  }

  const emitted = emitCatalogueModule({ "next.test.key": 'Quote "and" \\ slash' });
  assert.ok(emitted.startsWith("export default JSON.parse("));
  const jsonLiteral = emitted.slice("export default JSON.parse(".length, -");".length);
  assert.deepEqual(JSON.parse(JSON.parse(jsonLiteral) as string), {
    "next.test.key": 'Quote "and" \\ slash',
  });
});

for (const [locale, retention] of Object.entries({
  en: "By default, history keeps at least the latest 100 runs",
  de: "Standardmäßig bleiben mindestens die letzten 100 Läufe im Verlauf gespeichert",
  fr: "Par défaut, l’historique conserve au moins les 100 dernières exécutions",
  "pt-BR": "Por padrão, o histórico mantém pelo menos as últimas 100 execuções",
})) {
  test(`#2785: ${locale} Jobs history help describes the default retention minimum`, async () => {
    const core = await loadLocaleSection(locale, "core");
    assert.ok(core["next.jobs.historyHelp"]?.startsWith(retention), core["next.jobs.historyHelp"]);
  });
}

test("#2785: core and non-learn files never reference route-only locale sections", () => {
  const learnViolations: string[] = [];
  const taskViolations: string[] = [];
  for (const file of walkSourceFiles(SRC_ROOT)) {
    const rel = path.relative(SRC_ROOT, file).replaceAll(path.sep, "/");
    const content = readFileSync(file, "utf8");
    const keys = content.match(/\bnext\.[\w.-]+/g) ?? [];
    for (const key of keys) {
      const section = classifyCatalogueKey(key);
      if (section === "learn" && !rel.startsWith("routes/learn/")) {
        learnViolations.push(`${rel}: ${key}`);
      }
      if (section === "tasks" && !rel.startsWith("tasks/") && !rel.startsWith("tools/") && !rel.startsWith("guided/")) {
        taskViolations.push(`${rel}: ${key}`);
      }
    }
  }
  assert.deepEqual(learnViolations, []);
  assert.deepEqual(taskViolations, []);
});

test("#2785: glossary terms and tooltip definitions ship in core for TermLink outside Learn", async () => {
  const glossary = JSON.parse(
    readFileSync(path.join(SRC_ROOT, "routes/learn/content/glossary.json"), "utf8")
  ) as Record<string, { term: string; short: string; more: string }>;
  for (const locale of ["en", "de", "fr", "pt-BR"]) {
    const core = await loadLocaleSection(locale, "core");
    for (const [id, entry] of Object.entries(glossary)) {
      assert.equal(classifyCatalogueKey(entry.term), "core", `${id}: term`);
      assert.equal(classifyCatalogueKey(entry.short), "core", `${id}: short`);
      assert.equal(classifyCatalogueKey(entry.more), "learn", `${id}: more stays with Learn`);
      assert.equal(typeof core[entry.term], "string", `${locale}: ${entry.term}`);
      assert.equal(typeof core[entry.short], "string", `${locale}: ${entry.short}`);
    }
  }
});

test("#2785: ensureCatalogueSection lazily loads route sections and syncs them across locale switches", async (t) => {
  const original = snapshotCatalogues();
  t.after(() => {
    setLocale("en");
    if (original) installCatalogues(original);
  });

  const loads: string[] = [];
  installCatalogues({ en: { "next.core.hi": "Hello" } }, { section: "core" });
  registerSectionLoaders({
    en: {
      learn: () => {
        loads.push("en:learn");
        return Promise.resolve({ default: { "next.learn.glossary.dna": "DNA" } });
      },
      tasks: () => {
        loads.push("en:tasks");
        return Promise.resolve({ default: { "next.data.recipe.test": "Run" } });
      },
    },
    de: {
      core: () => {
        loads.push("de:core");
        return Promise.resolve({ default: { "next.core.hi": "Hallo" } });
      },
      learn: () => {
        loads.push("de:learn");
        return Promise.resolve({ default: { "next.learn.glossary.dna": "DNS" } });
      },
      tasks: () => {
        loads.push("de:tasks");
        return Promise.resolve({ default: { "next.data.recipe.test": "Starten" } });
      },
    },
  });

  setLocale("en");
  assert.equal(message("next.core.hi"), "Hello");
  assert.equal(message("next.learn.glossary.dna"), "next.learn.glossary.dna");

  await Promise.all([ensureCatalogueSection("learn"), ensureCatalogueSection("learn")]);
  assert.equal(message("next.learn.glossary.dna"), "DNA");
  assert.deepEqual(loads, ["en:learn"]);

  // Switching to German loads core + already-requested learn section (not unrequested tasks).
  setLocale("de");
  await ensureLocaleLoaded("de");
  assert.equal(message("next.core.hi"), "Hallo");
  assert.equal(message("next.learn.glossary.dna"), "DNS");
  assert.deepEqual(loads, ["en:learn", "de:core", "de:learn"]);

  // Requesting tasks while on German loads both en:tasks fallback and de:tasks.
  await ensureCatalogueSection("tasks");
  assert.equal(message("next.data.recipe.test"), "Starten");
  assert.deepEqual(loads, ["en:learn", "de:core", "de:learn", "en:tasks", "de:tasks"]);
});

test("#2785: transient English section failure propagates without caching broken route and succeeds on retry", async (t) => {
  const original = snapshotCatalogues();
  t.after(() => {
    setLocale("en");
    if (original) installCatalogues(original);
  });

  installCatalogues({ en: { "next.core.hi": "Hello" } }, { section: "core" });
  let enLearnAttempts = 0;
  let deLearnAttempts = 0;
  registerSectionLoaders({
    en: {
      learn: () => {
        enLearnAttempts += 1;
        if (enLearnAttempts === 1) {
          return Promise.reject(new Error("transient chunk load failure"));
        }
        return Promise.resolve({ default: { "next.learn.glossary.dna": "DNA" } });
      },
    },
    de: {
      learn: () => {
        deLearnAttempts += 1;
        return Promise.reject(new Error("de chunk offline"));
      },
    },
  });

  const route = makeLazy(async () => {
    await ensureCatalogueSection("learn");
    return { default: "LearnComponent" };
  });

  setLocale("en");
  await assert.rejects(route.load(), /transient chunk load failure/);
  assert.equal(route.current, undefined, "failed English section load must not cache the lazy route");
  assert.equal(enLearnAttempts, 1);
  assert.equal(message("next.learn.glossary.dna"), "next.learn.glossary.dna");

  // Retry succeeds cleanly and resolves the English catalogue instead of permanently exposing raw keys.
  const loaded = await route.load();
  assert.equal(loaded, "LearnComponent");
  assert.equal(route.current, "LearnComponent");
  assert.equal(enLearnAttempts, 2);
  assert.equal(message("next.learn.glossary.dna"), "DNA");

  // Non-English section failure still falls back gracefully to the loaded English section.
  setLocale("de");
  await ensureCatalogueSection("learn");
  assert.equal(deLearnAttempts, 1);
  assert.equal(message("next.learn.glossary.dna"), "DNA");
});
