import { createSubscriber } from "svelte/reactivity";

export const languages = { en: "English", de: "Deutsch", fr: "Français", "pt-BR": "Português do Brasil" } as const;
export type Locale = keyof typeof languages;
export type CatalogueSection = "core" | "learn" | "tasks";
export type LocaleTable = Readonly<Record<string, string>>;
export type Catalogues = Readonly<Record<Locale, LocaleTable>>;
type CatalogueLoader = () => Promise<{ default: LocaleTable }>;
type SectionLoaders = Partial<Record<Locale, Partial<Record<CatalogueSection, CatalogueLoader>>>>;
type Values = Record<string, string | number>;

let catalogues: Partial<Record<Locale, LocaleTable>> | undefined;
let loaders: Partial<Record<Locale, CatalogueLoader>> | undefined;
let sectionLoaders: SectionLoaders | undefined;
const loadingLocales = new Map<Locale, Promise<void>>();
const loadingSections = new Map<string, Promise<void>>();
const loadedSections = new Map<Locale, Set<CatalogueSection>>();
const requestedSections = new Set<CatalogueSection>(["core"]);
let locale: Locale = "en";
let notify: (() => void) | undefined;
const track = createSubscriber((update) => {
  notify = update;
  return () => {
    notify = undefined;
  };
});

export function isLocale(value: unknown): value is Locale {
  return typeof value === "string" && Object.hasOwn(languages, value);
}

export function systemLocale(preferences: readonly string[]): Locale {
  for (const preference of preferences) {
    const [primary] = preference.trim().toLowerCase().split("-");
    if (primary === "pt") return "pt-BR";
    if (isLocale(primary)) return primary;
  }
  return "en";
}

export function installCatalogues(
  value: Partial<Record<Locale, LocaleTable>>,
  options: { section?: CatalogueSection } = {}
) {
  catalogues = { ...value };
  loadedSections.clear();
  loadingSections.clear();
  requestedSections.clear();
  requestedSections.add("core");
  for (const key of Object.keys(value) as Locale[]) {
    if (!value[key]) continue;
    loadedSections.set(
      key,
      new Set<CatalogueSection>(options.section ? [options.section] : ["core", "learn", "tasks"])
    );
  }
  notify?.();
}

export function snapshotCatalogues(): Partial<Record<Locale, LocaleTable>> | undefined {
  return catalogues ? { ...catalogues } : undefined;
}

export function registerCatalogueLoaders(value: Partial<Record<Locale, CatalogueLoader>>) {
  loaders = value;
  sectionLoaders = undefined;
}

export function registerSectionLoaders(value: SectionLoaders) {
  sectionLoaders = value;
  loaders = undefined;
}

function loadLocaleSection(targetLocale: Locale, section: CatalogueSection): Promise<void> {
  if (loadedSections.get(targetLocale)?.has(section)) return Promise.resolve();
  const key = `${targetLocale}:${section}`;
  const existing = loadingSections.get(key);
  if (existing) return existing;
  const loader = sectionLoaders?.[targetLocale]?.[section];
  if (!loader) return Promise.resolve();
  const loadedPromise = loader().then(({ default: table }) => {
    catalogues = {
      ...catalogues,
      [targetLocale]: { ...catalogues?.[targetLocale], ...table },
    };
    let loaded = loadedSections.get(targetLocale);
    if (!loaded) {
      loaded = new Set<CatalogueSection>();
      loadedSections.set(targetLocale, loaded);
    }
    loaded.add(section);
    notify?.();
  });
  const handled =
    targetLocale === "en"
      ? loadedPromise
      : loadedPromise.catch(() => {
          // Fall back to the installed English catalogue if a non-English chunk cannot be loaded.
        });
  const pending = handled.finally(() => {
    loadingSections.delete(key);
  });
  loadingSections.set(key, pending);
  return pending;
}

export function ensureCatalogueSection(section: Exclude<CatalogueSection, "core">): Promise<void> {
  const tasks: Promise<void>[] = [loadLocaleSection("en", section)];
  if (locale !== "en") {
    tasks.push(loadLocaleSection(locale, section));
  }
  return Promise.all(tasks).then(() => {
    requestedSections.add(section);
  });
}

export function ensureLocaleLoaded(value: Locale): Promise<void> {
  if (sectionLoaders?.[value]) {
    const tasks = [...requestedSections].map((section) => loadLocaleSection(value, section));
    return Promise.all(tasks).then(() => undefined);
  }
  if (catalogues?.[value]) return Promise.resolve();
  const existing = loadingLocales.get(value);
  if (existing) return existing;
  const loader = loaders?.[value];
  if (!loader) return Promise.resolve();
  const pending = loader()
    .then(({ default: table }) => {
      catalogues = { ...catalogues, [value]: table };
      notify?.();
    })
    .catch(() => {
      // Fall back to the installed English catalogue if the chunk cannot be loaded.
    })
    .finally(() => {
      loadingLocales.delete(value);
    });
  loadingLocales.set(value, pending);
  return pending;
}

export function setLocale(value: Locale) {
  if (value !== "en") {
    const missingSection = sectionLoaders?.[value]
      ? [...requestedSections].some((section) => !loadedSections.get(value)?.has(section))
      : !catalogues?.[value];
    if (missingSection) {
      void ensureLocaleLoaded(value);
    }
  }
  if (locale === value) return;
  locale = value;
  notify?.();
}

export function activeLocale() {
  track();
  return locale;
}

export function formatNumber(value: number, options?: Intl.NumberFormatOptions, language = activeLocale()) {
  return new Intl.NumberFormat(language, options).format(value);
}

export function formatDate(value: Date | number, options?: Intl.DateTimeFormatOptions) {
  return new Intl.DateTimeFormat(activeLocale(), options).format(value);
}

export function formatList(values: string[], options?: Intl.ListFormatOptions) {
  return new Intl.ListFormat(activeLocale(), options).format(values);
}

function interpolate(template: string, language: Locale, values: Values) {
  return template.replace(/%\{(\w+)\}/g, (match: string, name: string) => {
    const value = Object.hasOwn(values, name) ? values[name] : undefined;
    return typeof value === "number" ? formatNumber(value, undefined, language) : (value ?? match);
  });
}

export function translate(
  tables: Partial<Record<Locale, LocaleTable>> | undefined,
  language: Locale,
  key: string,
  values: Values = {}
) {
  return interpolate(tables?.[language]?.[key] ?? tables?.en?.[key] ?? key, language, values);
}

export function message(key: string, values?: Values) {
  return translate(catalogues, activeLocale(), key, values);
}

export function localizedCopy<T>(value: T): T {
  if (typeof value === "string" && value.startsWith("next.")) return message(value) as T;
  if (Array.isArray(value)) return value.map((item: unknown) => localizedCopy(item)) as T;
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>).map(([key, item]) => [key, localizedCopy(item)])
    ) as T;
  }
  return value;
}

type PluralKeys = Partial<Record<Intl.LDMLPluralRule, string>> & { other: string };

export function translatePlural(
  tables: Partial<Record<Locale, LocaleTable>> | undefined,
  language: Locale,
  keys: PluralKeys,
  count: number,
  values: Values = {}
) {
  const keyFor = (locale: Locale) => keys[new Intl.PluralRules(locale).select(count)] ?? keys.other;
  const localKey = keyFor(language);
  const englishKey = keyFor("en");
  return interpolate(tables?.[language]?.[localKey] ?? tables?.en?.[englishKey] ?? englishKey, language, {
    ...values,
    count,
  });
}

export function plural(keys: PluralKeys, count: number, values?: Values) {
  return translatePlural(catalogues, activeLocale(), keys, count, values);
}
