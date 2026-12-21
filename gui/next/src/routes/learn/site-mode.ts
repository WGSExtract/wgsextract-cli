import { getContext } from "svelte";

/** Context key set only by the website build (site-render.ts) and its client (site-client.ts); the desktop app never sets it. */
export const learnSiteKey = Symbol("Learn website mode");

export type LearnSite = {
  /** The website page that explains a glossary term. */
  glossaryHref(term: string): string;
  /** The website page for an app Learn href (`/next/learn/...`); other hrefs are returned unchanged. */
  learnLink(appHref: string): string;
};

/** Website page for a Learn page and section, relative to the website's Learn folder. */
export function siteLearnHref(page = "index", anchor?: string) {
  if (page === "glossary") return anchor ? `glossary.html#term-${anchor}` : "glossary.html";
  return anchor ? `${page}.html#${anchor}` : `${page}.html`;
}

/** Map an app Learn href to its website page, or undefined when it is not a Learn href. */
export function siteLearnLink(appHref: string) {
  const learn = /^\/next\/learn(?:\/([a-z0-9-]+))?(?:\/([a-z0-9-]+))?$/.exec(appHref);
  return learn ? siteLearnHref(learn[1], learn[2]) : undefined;
}

/** Learn website links, shared by the server render and the browser hydration so both produce the same hrefs. */
export const learnSiteLinks: LearnSite = {
  glossaryHref: (term) => siteLearnHref("glossary", term),
  learnLink: (appHref) => siteLearnLink(appHref) ?? appHref,
};

/** The website settings when Learn is rendered for the website, otherwise undefined (desktop app). */
export function learnSite() {
  return getContext<LearnSite | undefined>(learnSiteKey);
}
