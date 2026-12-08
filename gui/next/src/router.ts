import { createSubscriber } from "svelte/reactivity";
import {
  buildKeyMap,
  buildSuffixMap,
  extractSuffix,
  findBySlug,
  formatEntitySlug,
  idSuffix,
  isValidSuffix,
  rememberShortJobId,
} from "./slugs.ts";

export const BASE_PATH = "/next";
export const LINK_NAMES_STORAGE_KEY = "wgse-next-link-names";

export interface RouteFile {
  id: string;
  name: string;
}

export interface RoutePerson {
  id: string;
  name: string;
  files: readonly RouteFile[];
}

let namesInLinks = true;
let activeRoute = "";
const personNames = new Map<string, string>();
const fileNames = new Map<string, string>();
let personKeys = new Map<string, string>();
let personSuffixes = new Map<string, string>();
let fileKeys = new Map<string, string>();
let fileSuffixes = new Map<string, string>();
const knownJobIds = new Set<string>();
let syncedPeople: readonly RoutePerson[] = [];
let syncedUnassigned: readonly RouteFile[] = [];

let notifyLinks: (() => void) | undefined;
const trackLinks = createSubscriber((update) => {
  notifyLinks = update;
  return () => {
    notifyLinks = undefined;
  };
});

let notifyRoute: (() => void) | undefined;
const trackRoute = createSubscriber((update) => {
  notifyRoute = update;
  return () => {
    notifyRoute = undefined;
  };
});

type RouteListener = (info: { route: string; fromPopState: boolean; state: unknown }) => void;
const routeListeners = new Set<RouteListener>();

export function useNamesInLinks(): boolean {
  trackLinks();
  return namesInLinks;
}

export function setUseNamesInLinks(next: boolean): void {
  if (namesInLinks === next) return;
  namesInLinks = next;
  notifyLinks?.();
}

export function readLinkNamesPreference(): boolean {
  try {
    return localStorage.getItem(LINK_NAMES_STORAGE_KEY) !== "false";
  } catch {
    return true;
  }
}

export function writeLinkNamesPreference(next: boolean): void {
  try {
    localStorage.setItem(LINK_NAMES_STORAGE_KEY, next ? "true" : "false");
  } catch {
    /* In-memory only. */
  }
}

export function syncRouteEntities(people: readonly RoutePerson[], unassigned: readonly RouteFile[]): void {
  syncedPeople = people;
  syncedUnassigned = unassigned;
  let changed = false;
  let personIdsChanged = false;
  let fileIdsChanged = false;
  const seenPeople = new Set<string>();
  const seenFiles = new Set<string>();
  for (const person of people) {
    seenPeople.add(person.id);
    if (!personNames.has(person.id)) personIdsChanged = true;
    if (personNames.get(person.id) !== person.name) {
      personNames.set(person.id, person.name);
      changed = true;
    }
    for (const file of person.files) {
      seenFiles.add(file.id);
      if (!fileNames.has(file.id)) fileIdsChanged = true;
      if (fileNames.get(file.id) !== file.name) {
        fileNames.set(file.id, file.name);
        changed = true;
      }
    }
  }
  for (const file of unassigned) {
    seenFiles.add(file.id);
    if (!fileNames.has(file.id)) fileIdsChanged = true;
    if (fileNames.get(file.id) !== file.name) {
      fileNames.set(file.id, file.name);
      changed = true;
    }
  }
  for (const id of [...personNames.keys()]) {
    if (!seenPeople.has(id)) {
      personNames.delete(id);
      personIdsChanged = true;
      changed = true;
    }
  }
  for (const id of [...fileNames.keys()]) {
    if (!seenFiles.has(id)) {
      fileNames.delete(id);
      fileIdsChanged = true;
      changed = true;
    }
  }
  if (personIdsChanged) {
    personKeys = buildKeyMap(seenPeople, personKeys);
    personSuffixes = buildSuffixMap(personKeys);
  }
  if (fileIdsChanged) {
    fileKeys = buildKeyMap(seenFiles, fileKeys);
    fileSuffixes = buildSuffixMap(fileKeys);
  }
  if (changed) notifyLinks?.();
}

export function syncRouteJobs(jobs: Iterable<{ id: string }>): void {
  const next = new Set<string>();
  for (const job of jobs) next.add(job.id);
  let changed = next.size !== knownJobIds.size;
  if (!changed) {
    for (const id of next) {
      if (!knownJobIds.has(id)) {
        changed = true;
        break;
      }
    }
  }
  if (!changed) return;
  knownJobIds.clear();
  for (const id of next) knownJobIds.add(id);
  notifyLinks?.();
}

export function personLinkSlug(person: { id: string; name?: string } | string): string {
  trackLinks();
  const id = typeof person === "string" ? person : person.id;
  const name = typeof person === "string" ? personNames.get(id) : (person.name ?? personNames.get(id));
  const suffix = personSuffixes.get(id) ?? idSuffix(id, personKeys);
  return formatEntitySlug(suffix, name, namesInLinks);
}

export function fileLinkSlug(file: { id: string; name?: string } | string): string {
  trackLinks();
  const id = typeof file === "string" ? file : file.id;
  const name = typeof file === "string" ? fileNames.get(id) : (file.name ?? fileNames.get(id));
  const suffix = fileSuffixes.get(id) ?? idSuffix(id, fileKeys);
  return formatEntitySlug(suffix, name, namesInLinks);
}

export function routeFileKeys(): ReadonlyMap<string, string> {
  trackLinks();
  return fileKeys;
}

export function jobLinkSlug(id: string): string {
  trackLinks();
  return rememberShortJobId(id, knownJobIds);
}

function appendQuery(path: string, query: URLSearchParams): string {
  const text = query.toString();
  return text ? `${path}?${text}` : path;
}

/** Canonicalizes person/file segments, `?source=` entries and dependency `?from=` routes for the current privacy mode. */
export function canonicalizeRoute(
  route: string,
  entities?: { people: readonly RoutePerson[]; unassigned: readonly RouteFile[] },
  allowDependencyFrom = true
): string | undefined {
  trackLinks();
  const people = entities?.people ?? syncedPeople;
  const unassigned = entities?.unassigned ?? syncedUnassigned;
  const allFiles = [...people.flatMap((person) => person.files), ...unassigned];
  const useSynced = !entities || (people === syncedPeople && unassigned === syncedUnassigned);
  const pKeys = useSynced
    ? personKeys
    : buildKeyMap(
        people.map((person) => person.id),
        personKeys
      );
  const pSuffixes = useSynced ? personSuffixes : buildSuffixMap(pKeys);
  const fKeys = useSynced
    ? fileKeys
    : buildKeyMap(
        allFiles.map((file) => file.id),
        fileKeys
      );
  const fSuffixes = useSynced ? fileSuffixes : buildSuffixMap(fKeys);
  const pSlug = (person: RoutePerson) =>
    encodeURIComponent(
      formatEntitySlug(pSuffixes.get(person.id) ?? idSuffix(person.id, pKeys), person.name, namesInLinks)
    );
  const fQuerySlug = (file: RouteFile) =>
    formatEntitySlug(fSuffixes.get(file.id) ?? idSuffix(file.id, fKeys), file.name, namesInLinks);
  const fSlug = (file: RouteFile) => encodeURIComponent(fQuerySlug(file));
  const fallbackQuery = (value: string): string | undefined => {
    if (namesInLinks) return undefined;
    const suffix = extractSuffix(value);
    return isValidSuffix(suffix) && suffix !== value ? suffix : undefined;
  };
  const fallbackSegment = (segment: string): string | undefined => {
    const suffix = fallbackQuery(segment);
    return suffix ? encodeURIComponent(suffix) : undefined;
  };
  const canonicalizeGuided = (
    prefix: "ancestry" | "convert",
    section: { personSlug?: string; fileSlug?: string }
  ): string | undefined => {
    if (!section.personSlug) return undefined;
    const person = findBySlug(people, section.personSlug, pKeys);
    const nextPerson = person ? pSlug(person) : fallbackSegment(section.personSlug);
    const file = person && section.fileSlug ? findBySlug(person.files, section.fileSlug, fKeys) : undefined;
    const nextFile = section.fileSlug ? (file ? fSlug(file) : fallbackSegment(section.fileSlug)) : undefined;
    if (!nextPerson && !nextFile) return undefined;
    const filePart = section.fileSlug ? `/${nextFile ?? section.fileSlug}` : "";
    return appendQuery(`${prefix}/${nextPerson ?? section.personSlug}${filePart}`, parsed.query);
  };

  const parsed = parseRoute(route);
  if (parsed.personSlug) {
    const person = findBySlug(people, parsed.personSlug, pKeys);
    const nextSlug = person ? pSlug(person) : fallbackSegment(parsed.personSlug);
    return nextSlug ? appendQuery(`people/${nextSlug}`, parsed.query) : undefined;
  }
  if (parsed.ancestry?.personSlug) return canonicalizeGuided("ancestry", parsed.ancestry);
  if (parsed.convert?.personSlug) return canonicalizeGuided("convert", parsed.convert);
  if (parsed.dnaTest?.personSlug) {
    const person = findBySlug(people, parsed.dnaTest.personSlug, pKeys);
    const nextSlug = person ? pSlug(person) : fallbackSegment(parsed.dnaTest.personSlug);
    return nextSlug ? appendQuery(`dna-test/${nextSlug}`, parsed.query) : undefined;
  }
  if (parsed.addPersonSlug) {
    const person = findBySlug(people, parsed.addPersonSlug, pKeys);
    const nextSlug = person ? pSlug(person) : fallbackSegment(parsed.addPersonSlug);
    return nextSlug ? appendQuery(`add/${nextSlug}`, parsed.query) : undefined;
  }
  if (parsed.assignFileSlug) {
    const file = findBySlug(unassigned, parsed.assignFileSlug, fKeys);
    const nextSlug = file ? fSlug(file) : fallbackSegment(parsed.assignFileSlug);
    return nextSlug ? appendQuery(`add/file/${nextSlug}`, parsed.query) : undefined;
  }
  if (parsed.tools && parsed.toolSlug) {
    const segments = ["tools", parsed.toolSlug];
    let touched = false;
    if (parsed.toolPersonSlug === "unassigned") {
      segments.push("unassigned");
      if (parsed.toolFileSlug) {
        const file = findBySlug(unassigned, parsed.toolFileSlug, fKeys);
        const nextFile = file ? fSlug(file) : fallbackSegment(parsed.toolFileSlug);
        if (nextFile) touched = true;
        segments.push(nextFile ?? parsed.toolFileSlug);
      }
    } else if (parsed.toolPersonSlug) {
      const person = findBySlug(people, parsed.toolPersonSlug, pKeys);
      const nextPerson = person ? pSlug(person) : fallbackSegment(parsed.toolPersonSlug);
      if (nextPerson) touched = true;
      segments.push(nextPerson ?? parsed.toolPersonSlug);
      if (parsed.toolFileSlug) {
        const file = person ? findBySlug(person.files, parsed.toolFileSlug, fKeys) : undefined;
        const nextFile = file ? fSlug(file) : fallbackSegment(parsed.toolFileSlug);
        if (nextFile) touched = true;
        segments.push(nextFile ?? parsed.toolFileSlug);
      }
    }
    const nextQuery = new URLSearchParams();
    for (const [key, value] of parsed.query.entries()) {
      if (key === "source" && value) {
        const file = findBySlug(allFiles, value, fKeys);
        const nextSource = file ? fQuerySlug(file) : fallbackQuery(value);
        if (nextSource) touched = true;
        nextQuery.append("source", nextSource ?? value);
      } else {
        nextQuery.append(key, value);
      }
    }
    return touched ? appendQuery(segments.join("/"), nextQuery) : undefined;
  }
  if (allowDependencyFrom && (parsed.path === "tools/programs" || parsed.path === "setup")) {
    const from = parsed.query.get("from");
    if (!from) return undefined;
    const canonicalFrom = canonicalizeRoute(from, entities, false);
    if (!canonicalFrom || canonicalFrom === from) return undefined;
    const nextQuery = new URLSearchParams();
    for (const [key, value] of parsed.query.entries()) {
      nextQuery.append(key, key === "from" ? canonicalFrom : value);
    }
    return appendQuery(parsed.path, nextQuery);
  }
  return undefined;
}

/** Builds a canonical `/next/...` path URL from a route string or path and optional query parameters. */
export function routeHref(target: string, query?: URLSearchParams | string): string {
  let clean = target.trim();
  const qIndex = clean.indexOf("?");
  let existingQuery = "";
  if (qIndex >= 0) {
    existingQuery = clean.slice(qIndex + 1);
    clean = clean.slice(0, qIndex);
  }
  if (clean === BASE_PATH || clean === `${BASE_PATH}/`) clean = "";
  else if (clean.startsWith(`${BASE_PATH}/`)) clean = clean.slice(BASE_PATH.length + 1);
  clean = clean.replace(/^\/+|\/+$/g, "");
  const queryText =
    query instanceof URLSearchParams
      ? query.toString()
      : typeof query === "string"
        ? query.replace(/^\?/, "")
        : existingQuery;
  const base = clean ? `${BASE_PATH}/${clean}` : `${BASE_PATH}/`;
  return queryText ? `${base}?${queryText}` : base;
}

/** Converts a browser pathname + search under `/next` to the internal route string (e.g. `people/minoo-8dsaf2`). */
export function routeFromLocation(pathname: string, search = ""): string {
  let clean = pathname;
  if (clean === BASE_PATH || clean === `${BASE_PATH}/`) clean = "";
  else if (clean.startsWith(`${BASE_PATH}/`)) clean = clean.slice(BASE_PATH.length + 1);
  clean = clean.replace(/^\/+|\/+$/g, "");
  const query = search.startsWith("?") ? search : search ? `?${search}` : "";
  return query ? `${clean}${query}` : clean;
}

export function currentPath(): string {
  return `${location.pathname}${location.search}`;
}

export function currentRoute(): string {
  trackRoute();
  if (typeof location !== "undefined" && !routeListeners.size) {
    return routeFromLocation(location.pathname, location.search);
  }
  return activeRoute;
}

export function isInternalNextHref(href: string): boolean {
  if (!href) return false;
  try {
    const base = typeof location !== "undefined" ? location.href : "http://127.0.0.1/next/";
    const url = new URL(href, base);
    if (typeof location !== "undefined" && url.origin !== location.origin) return false;
    if (url.pathname === BASE_PATH) return true;
    return url.pathname.startsWith(`${BASE_PATH}/`) && !url.pathname.startsWith(`${BASE_PATH}/assets/`);
  } catch {
    return false;
  }
}

export interface ParsedRoute {
  path: string;
  query: URLSearchParams;
  isLibrary: boolean;
  personSlug?: string;
  addPersonSlug?: string;
  assignFileSlug?: string;
  isAdding: boolean;
  ancestry?: { personSlug?: string; fileSlug?: string };
  convert?: { personSlug?: string; fileSlug?: string };
  dnaTest?: { personSlug?: string };
  jobSlug?: string;
  statesRoute: boolean;
  jobsRoute: boolean;
  access: "viewer" | "phone" | null;
  settings: boolean;
  toolSlug?: string;
  toolPersonSlug?: string;
  toolFileSlug?: string;
  tools: boolean;
}

/** Parses an internal route string (without `/next/` prefix) into structured route matches. */
export function parseRoute(route: string): ParsedRoute {
  const qIndex = route.indexOf("?");
  const path = qIndex >= 0 ? route.slice(0, qIndex) : route;
  const query = new URLSearchParams(qIndex >= 0 ? route.slice(qIndex + 1) : "");
  const segments = path ? path.split("/") : [];
  const [head, second, third, fourth] = segments;

  const isLibrary = path === "";
  const personSlug = head === "people" && segments.length === 2 && second ? second : undefined;
  const isAdding =
    head === "add" && (segments.length === 1 || segments.length === 2 || (segments.length === 3 && second === "file"));
  const addPersonSlug = head === "add" && segments.length === 2 && second && second !== "file" ? second : undefined;
  const assignFileSlug = head === "add" && segments.length === 3 && second === "file" && third ? third : undefined;
  const ancestry = head === "ancestry" && segments.length <= 3 ? { personSlug: second, fileSlug: third } : undefined;
  const convert = head === "convert" && segments.length <= 3 ? { personSlug: second, fileSlug: third } : undefined;
  const dnaTest = head === "dna-test" && segments.length <= 2 ? { personSlug: second } : undefined;
  const jobSlug =
    head === "jobs" && segments.length === 2 && second && /^[A-Za-z0-9-]+$/.test(second) ? second : undefined;
  const statesRoute = path === "states";
  const jobsRoute = path === "jobs" || jobSlug !== undefined || statesRoute;
  const access = path === "viewer" || path === "phone" ? path : null;
  const settings = path === "setup" || path === "settings" || path === "settings/network";
  const isToolPrograms = path === "tools/programs";
  const tools =
    path === "tools" || (head === "tools" && !isToolPrograms && segments.length >= 2 && segments.length <= 4);
  const toolSlug = tools && second ? second : undefined;
  const toolPersonSlug = tools && third ? third : undefined;
  const toolFileSlug = tools && fourth ? fourth : undefined;

  return {
    path,
    query,
    isLibrary,
    personSlug,
    addPersonSlug,
    assignFileSlug,
    isAdding,
    ancestry,
    convert,
    dnaTest,
    jobSlug,
    statesRoute,
    jobsRoute,
    access,
    settings,
    toolSlug,
    toolPersonSlug,
    toolFileSlug,
    tools,
  };
}

function emitRouteChange(fromPopState: boolean, state: unknown): void {
  const next = routeFromLocation(location.pathname, location.search);
  activeRoute = next;
  notifyRoute?.();
  for (const listener of routeListeners) listener({ route: next, fromPopState, state });
}

export function onRouteChange(listener: RouteListener): () => void {
  routeListeners.add(listener);
  return () => {
    routeListeners.delete(listener);
  };
}

/** Navigates within `/next` via the History API without a full page reload. */
export function navigate(target: string, options?: { replace?: boolean; state?: unknown }): void {
  const href = routeHref(target);
  const same = href === currentPath();
  if (options?.replace) {
    history.replaceState(options.state ?? null, "", href);
  } else if (!same) {
    history.pushState(options?.state ?? null, "", href);
  } else {
    return;
  }
  emitRouteChange(false, history.state);
}

/** Updates the browser address bar with replaceState without triggering a full route transition. */
export function replaceUrl(target: string, state: unknown = history.state): void {
  const href = routeHref(target);
  if (href === currentPath()) return;
  history.replaceState(state, "", href);
  const next = routeFromLocation(location.pathname, location.search);
  if (next !== activeRoute) {
    activeRoute = next;
    notifyRoute?.();
  }
}

/** Installs History API listeners (popstate + same-origin `/next/*` anchor click interception). */
export function installRouter(listener: RouteListener): () => void {
  activeRoute = routeFromLocation(location.pathname, location.search);
  const unsubscribe = onRouteChange(listener);
  const handlePopState = (event: PopStateEvent) => {
    emitRouteChange(true, event.state);
  };
  const handleClick = (event: MouseEvent) => {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    )
      return;
    const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
    if (!link) return;
    if (link.hasAttribute("download") || link.getAttribute("target")) return;
    const rel = link.getAttribute("rel")?.toLowerCase().split(/\s+/) ?? [];
    if (rel.includes("external")) return;
    const rawHref = link.getAttribute("href");
    if (!rawHref || rawHref.startsWith("#")) return;
    const url = new URL(rawHref, location.href);
    if (url.origin !== location.origin) return;
    if (
      url.pathname !== BASE_PATH &&
      (!url.pathname.startsWith(`${BASE_PATH}/`) || url.pathname.startsWith(`${BASE_PATH}/assets/`))
    )
      return;
    event.preventDefault();
    const dest = `${url.pathname}${url.search}`;
    if (dest !== currentPath()) navigate(dest);
  };
  window.addEventListener("popstate", handlePopState);
  document.addEventListener("click", handleClick);
  return () => {
    unsubscribe();
    window.removeEventListener("popstate", handlePopState);
    document.removeEventListener("click", handleClick);
  };
}
