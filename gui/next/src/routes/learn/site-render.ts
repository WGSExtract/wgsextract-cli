// Website build entry: server-renders the app's Learn lessons and glossary for the project website.
// Loaded through Vite SSR by scripts/build-learn-site.mjs; the desktop app never imports it.
import type { Component } from "svelte";
import { render } from "svelte/server";
import { installCatalogues, message, setLocale, type Locale, type LocaleTable } from "../../locale.ts";
import Index from "./Index.svelte";
import SiteLesson from "./SiteLesson.svelte";
import { lessons } from "./content/lessons.ts";
import { exampleDisclosures, lessonPage, type ExampleDisclosures } from "./routes.ts";
import type { LearnIslandData } from "./site-client.ts";
import { learnIslandScript, learnIslands, type LearnIslandName } from "./site-islands.ts";
import { learnSiteKey, learnSiteLinks } from "./site-mode.ts";
import { rewriteAppLinks } from "./site-links.ts";

const lessonBodies = import.meta.glob<{ default: Component }>("./content/lessons/*.svelte", { eager: true });

export type LearnSitePage = {
  /** Output path inside the site's Learn folder, for example `dna.html`. */
  path: string;
  title: string;
  description: string;
  body: string;
  /** Component styles that the page's markup needs. */
  css: string[];
  /** Island scripts the page loads, relative to the page, for example `learn-glossary.js`. */
  scripts: string[];
};

export type LearnSiteOptions = {
  locale: Locale;
  catalogue: LocaleTable;
  /** Relative path from a Learn page to the site root, for example `../`. */
  siteRoot: string;
  /** Shown after the link text of an app-only task, for example "in the desktop app". */
  desktopOnly: string;
};

function siteContext(page: string) {
  const examples: ExampleDisclosures = { isOpen: () => false, setOpen: () => {} };
  return new Map<unknown, unknown>([
    [learnSiteKey, learnSiteLinks],
    [lessonPage, () => page],
    [exampleDisclosures, examples],
  ]);
}

const styles = (head: string) => [...head.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)].map((match) => match[1] ?? "");

/** One island rendered on its own, so the browser can hydrate it with the same component and props. */
function renderIsland(name: LearnIslandName, props: Record<string, unknown>, options: LearnSiteOptions) {
  const island = learnIslands[name];
  const { head, body } = render(island.component, { props, context: siteContext(name) });
  const strings = Object.fromEntries(
    Object.entries(options.catalogue).filter(([key]) => island.keyPrefixes.some((prefix) => key.startsWith(prefix)))
  );
  const data: LearnIslandData = { locale: options.locale, strings, props };
  const json = JSON.stringify(data).replaceAll("<", "\\u003c");
  const html =
    `<div class="learn-island" data-learn-island="${name}">${body}</div>` +
    `<script type="application/json" data-learn-island-data="${name}">${json}</script>`;
  return { body, html, css: styles(head) };
}

function renderPage<Props extends Record<string, unknown>>(
  component: Component<Props>,
  props: Props,
  page: string,
  options: LearnSiteOptions
) {
  const { head, body } = render(component, { props, context: siteContext(page) });
  let html = body;
  const scripts: string[] = [];
  // Swap each interactive diagram for its own render, which carries the root markers hydrate() needs.
  for (const name of ["coverage-breadth", "genotype-support"] as const) {
    if (!html.includes(`data-diagram="${name}"`)) continue;
    const island = renderIsland(name, {}, options);
    const inner = island.body.replace(/^<!--\[-->/, "").replace(/<!--\]-->$/, "");
    if (!html.includes(inner)) throw new Error(`${page}: the ${name} diagram differs from its island render`);
    html = html.replace(inner, () => island.html);
    scripts.push(learnIslandScript(name));
  }
  return { body: rewriteAppLinks(html, options), css: styles(head), scripts };
}

/** Render the Learn index, every lesson and the glossary in one locale. */
export function renderLearnSite(options: LearnSiteOptions): LearnSitePage[] {
  installCatalogues({ [options.locale]: options.catalogue });
  setLocale(options.locale);
  const pages: LearnSitePage[] = [
    {
      path: "index.html",
      title: message("next.ui.routes.index.understand-your-genome"),
      description: message("next.ui.routes.index.eight-short-guides-written-for-curious"),
      ...renderPage(Index, {}, "index", options),
    },
  ];
  for (const lesson of lessons) {
    const body = lessonBodies[`./content/lessons/${lesson.id}.svelte`];
    if (!body) throw new Error(`No lesson body for ${lesson.id}`);
    const Body = body.default;
    pages.push({
      path: `${lesson.id}.html`,
      title: message(lesson.title),
      description: message(lesson.summary),
      ...renderPage(SiteLesson, { id: lesson.id, Body }, lesson.id, options),
    });
  }
  const glossary = renderIsland("glossary", { showReturn: true }, options);
  pages.push({
    path: "glossary.html",
    title: message("next.learn.glossary"),
    description: message("next.ui.routes.glossary.search-any-acronym-or-term-below"),
    body: rewriteAppLinks(glossary.html, options),
    css: glossary.css,
    scripts: [learnIslandScript("glossary")],
  });
  return pages;
}
