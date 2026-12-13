import { diagnosticDocUrl } from "../../../../shared/docs-links.js";
import { learnDocUrl } from "../../../../shared/learn-doc-links.js";
import { lineageLinkUrl } from "../../../../shared/lineage-links.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { requireNetworkChoice } from "../network-settings.js";
import { openSystemBrowser } from "../system-browser.js";
import { requireViewerLoopback } from "../viewer-files.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";

async function resolveExternalUrl(href: unknown): Promise<URL> {
    // Classify canonical sample-derived lineage links (YFull, HRAS, FamilyTreeDNA Discover)
    // before static links so they always require network consent and respect Network mode.
    const lineage = lineageLinkUrl(href);
    if (lineage) {
        await requireNetworkChoice("external");
        return lineage;
    }
    const staticDoc = diagnosticDocUrl(href) ?? learnDocUrl(href);
    if (staticDoc) return staticDoc;
    throw new HttpError(400, "Invalid documentation URL.");
}

export function docsRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/next/docs/link": async (request, response) => {
            const { url: href } = await readBody(request, context);
            const url = await resolveExternalUrl(href);
            json(response, { href: url.href });
        },
        "/api/docs/open": async (request, response) => {
            requireViewerLoopback(request);
            const { url: href } = await readBody(request, context);
            const url = await resolveExternalUrl(href);
            await (context.openBrowser ?? openSystemBrowser)(url);
            json(response, { ok: true });
        },
    };
}
