import { lineageLinkUrl } from "./lineage-links.js";
import { defaultPolicy } from "./policy.js";

/**
 * Canonical rendered-HTML documentation URLs (from central policy network_links.docs)
 * and safe inline linkification for error banners, result notices, and terminal logs.
 */

const docsPolicy = defaultPolicy().network_links.docs;

export const SITE_BASE_URL = docsPolicy.site_base_url;
export const CLI_DOCS_BASE_URL = docsPolicy.cli_docs_base_url;
export const APP_DOCS_BASE_URL = docsPolicy.app_docs_base_url;
export const APP_DEVDOCS_BASE_URL = docsPolicy.app_devdocs_base_url;
export const DIAGNOSTIC_DOC = docsPolicy.diagnostic_doc;
export const DOCUMENTED_WARNINGS: ReadonlySet<string> = new Set(docsPolicy.documented_warnings);
const diagnosticDocHtml = DIAGNOSTIC_DOC.endsWith(".md")
    ? `${DIAGNOSTIC_DOC.slice(0, -3)}.html`
    : DIAGNOSTIC_DOC.endsWith(".html")
        ? DIAGNOSTIC_DOC
        : `${DIAGNOSTIC_DOC}.html`;
const diagnosticDocPrefix = `${CLI_DOCS_BASE_URL}/${diagnosticDocHtml}#`;

/** Accept only the fixed public diagnostic page, with a code as its fragment. */
export function diagnosticDocUrl(value: unknown): URL | undefined {
    if (typeof value !== "string" || !value.startsWith(diagnosticDocPrefix)) return undefined;
    const fragment = value.slice(diagnosticDocPrefix.length);
    if (!/^[a-z]/.test(fragment) || /[^a-z0-9_]/.test(fragment) || fragment.length > 100) return undefined;
    return new URL(`${diagnosticDocPrefix}${fragment}`);
}

function docAnchor(href: string, label: string): string {
    const url = diagnosticDocUrl(href);
    if (url) return diagnosticAction(url, label);
    return `<a class="doc-link" href="${escapeHTML(href)}" target="_blank" rel="noopener noreferrer">${escapeHTML(label)}</a>`;
}

function diagnosticAction(url: URL, label: string): string {
    return `<button type="button" class="doc-link" data-diagnostic-doc="${escapeHTML(url.href)}">${escapeHTML(label)}</button>`;
}

function lineageAction(url: URL, label: string): string {
    return `<button type="button" class="doc-link" data-lineage-link="${escapeHTML(url.href)}">${escapeHTML(label)}</button>`;
}

/** Replace the CLI card writer's standalone anchors before inserting a card in the app. */
export function renderCardDocActions(html: string, label: string): string {
    return html
        .replaceAll(/<a data-diagnostic-doc href="([^"]*)" target="_blank" rel="noopener noreferrer">[^<]*<\/a>/g, (anchor, href) => {
            const url = diagnosticDocUrl(href);
            return url ? diagnosticAction(url, label) : anchor;
        })
        .replaceAll(/<a data-lineage-link href="([^"]*)" target="_blank" rel="noopener noreferrer">([^<]*)<\/a>/g, (anchor, href, text) => {
            const url = lineageLinkUrl(href.replaceAll("&amp;", "&"));
            return url ? lineageAction(url, text) : anchor;
        });
}

export function renderDiagnosticMessage(message: string, docUrl: string | undefined, label: string): string {
    const text = renderTextWithDocLinks(message);
    const url = diagnosticDocUrl(docUrl);
    return url && !text.includes(`data-diagnostic-doc="${url.href}"`) ? `${text} ${diagnosticAction(url, label)}` : text;
}

const htmlEscapes: Record<string, string> = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
};

function escapeHTML(value: string): string {
    return value.replace(/[&<>"']/g, (ch) => htmlEscapes[ch] ?? ch);
}

/** Map a repository doc path (docs/*.md, gui/docs/*.md, gui/devdocs/*.md) to its rendered wgse.bio HTML URL. */
export function docUrl(docPath: string, fragment?: string): string {
    const hashIndex = docPath.indexOf("#");
    const rawPath = hashIndex >= 0 ? docPath.slice(0, hashIndex) : docPath;
    const frag = fragment ?? (hashIndex >= 0 ? docPath.slice(hashIndex + 1) : "");
    const clean = rawPath.trim().replace(/^\.?\//, "");
    let base = CLI_DOCS_BASE_URL;
    let rel = clean;
    if (clean.startsWith("gui/devdocs/")) {
        base = APP_DEVDOCS_BASE_URL;
        rel = clean.slice("gui/devdocs/".length);
    }
    else if (clean.startsWith("gui/docs/")) {
        base = APP_DOCS_BASE_URL;
        rel = clean.slice("gui/docs/".length);
    }
    else if (clean.startsWith("docs/")) {
        base = CLI_DOCS_BASE_URL;
        rel = clean.slice("docs/".length);
    }
    const htmlRel = rel === "README.md"
        ? "index.html"
        : rel.endsWith(".md")
            ? `${rel.slice(0, -3)}.html`
            : rel.endsWith(".html")
                ? rel
                : `${rel}.html`;
    return frag ? `${base}/${htmlRel}#${frag}` : `${base}/${htmlRel}`;
}

const siteOriginEscaped = new URL(SITE_BASE_URL).origin.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
// Matches either an explicit canonical docs-site URL or a bare repo doc reference (docs/*.md, gui/docs/*.md, gui/devdocs/*.md).
const docLinkPattern = new RegExp(
    `(?:${siteOriginEscaped}\\/[^\\s<>()'"\`{}\\]\\[]+|(?<![A-Za-z0-9_./:-])(?:gui\\/(?:docs|devdocs)|docs)\\/[A-Za-z0-9_./-]+\\.md(?:#[A-Za-z0-9_-]+)?)`,
    "g",
);

function trimTrailingPunctuation(raw: string): { core: string; trailing: string } {
    let end = raw.length;
    while (end > 0 && ".,;:!?".includes(raw[end - 1] ?? "")) {
        end -= 1;
    }
    return { core: raw.slice(0, end), trailing: raw.slice(end) };
}

/**
 * HTML-escapes plain text and turns wgse.bio URLs and bare repo doc paths (e.g. docs/privacy.md)
 * into clickable external links that open the rendered HTML docs in the user's browser.
 */
export function renderTextWithDocLinks(value: unknown): string {
    const text = String(value ?? "");
    if (!text) {
        return "";
    }
    let out = "";
    let lastIndex = 0;
    docLinkPattern.lastIndex = 0;
    let match: RegExpExecArray | null;
    while ((match = docLinkPattern.exec(text)) !== null) {
        const start = match.index;
        const { core, trailing } = trimTrailingPunctuation(match[0]);
        out += escapeHTML(text.slice(lastIndex, start));
        const href = core.startsWith("https://") ? core : docUrl(core);
        out += docAnchor(href, core);
        if (trailing) {
            out += escapeHTML(trailing);
        }
        lastIndex = start + match[0].length;
    }
    out += escapeHTML(text.slice(lastIndex));
    return out;
}
