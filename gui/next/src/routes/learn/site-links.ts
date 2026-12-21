// Website links for the Learn pages rendered by site-render.ts.
import { taskHref, toolTaskHref } from "../../tasks/routes.ts";
import { siteLearnLink } from "./site-mode.ts";

/** App pages that have a matching website page, relative to the site root. */
const siteDocs: [appHref: string, sitePath: string][] = [
  [taskHref("haplogroups"), "docs/lineage.html"],
  [toolTaskHref("relatedness"), "docs/relate.html"],
  [toolTaskHref("call-variants"), "docs/variants.html"],
  [toolTaskHref("report"), "docs/personal-report.html"],
  [toolTaskHref("variant-table"), "docs/variant-table.html"],
  [toolTaskHref("vcf-quality"), "docs/variant-confidence.html"],
  [toolTaskHref("clinvar"), "docs/lookup.html"],
  ["/next/viewer", "app/docs/genome-viewer.html"],
  ["/next/references/data", "app/docs/reference-data.html"],
  ["/next/references/genomes?genome=hs38", "app/docs/reference-genomes.html"],
  ["/next/settings", "app/docs/settings.html"],
];

/** Map an app href to a website href, or undefined when only the desktop app has that page. */
export function siteHref(appHref: string, siteRoot: string): string | undefined {
  const learn = siteLearnLink(appHref);
  if (learn) return learn;
  const doc = siteDocs.find(([href]) => href === appHref);
  return doc ? siteRoot + doc[1] : undefined;
}

const decode = (value: string) => value.replaceAll("&amp;", "&");

/** Point app links at website pages; links to app-only pages become text that says where to find them. */
export function rewriteAppLinks(html: string, options: { siteRoot: string; desktopOnly: string }) {
  return html.replace(
    /<a\b([^>]*?)\shref="((?:\/next|\/classic)[^"]*)"([^>]*)>([\s\S]*?)<\/a>/g,
    (_match, before: string, href: string, after: string, inner: string) => {
      const target = siteHref(decode(href), options.siteRoot);
      if (target) return `<a${before} href="${target}"${after}>${inner}</a>`;
      return `<span class="learn-desktop-only">${inner} (${options.desktopOnly})</span>`;
    }
  );
}
