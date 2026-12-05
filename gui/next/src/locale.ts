import { createSubscriber } from "svelte/reactivity";

export const languages = { en: "English", de: "Deutsch", fr: "Français", "pt-BR": "Português do Brasil" } as const;
export type Locale = keyof typeof languages;
export type Catalogues = Readonly<Record<Locale, Readonly<Record<string, string>>>>;
type Values = Record<string, string | number>;

let catalogues: Catalogues | undefined;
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

export function installCatalogues(value: Catalogues) {
  catalogues = value;
}

export function setLocale(value: Locale) {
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

export function translate(tables: Catalogues | undefined, language: Locale, key: string, values: Values = {}) {
  return interpolate(tables?.[language][key] ?? tables?.en[key] ?? key, language, values);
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
  tables: Catalogues | undefined,
  language: Locale,
  keys: PluralKeys,
  count: number,
  values: Values = {}
) {
  const keyFor = (locale: Locale) => keys[new Intl.PluralRules(locale).select(count)] ?? keys.other;
  const localKey = keyFor(language);
  const englishKey = keyFor("en");
  return interpolate(tables?.[language][localKey] ?? tables?.en[englishKey] ?? englishKey, language, {
    ...values,
    count,
  });
}

export function plural(keys: PluralKeys, count: number, values?: Values) {
  return translatePlural(catalogues, activeLocale(), keys, count, values);
}
