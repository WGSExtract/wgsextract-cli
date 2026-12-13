import { safePublicHttpsUrl } from "../../../../shared/learn-doc-links.js";
import { lineageLinkUrl } from "../../../../shared/lineage-links.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { requireNetworkChoice } from "../network-settings.js";
import { openSystemBrowser } from "../system-browser.js";
import { requireViewerLoopback } from "../viewer-files.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";

function isSampleDerivedLineageUrl(url: URL): boolean {
    const host = url.hostname.toLowerCase();
    return (
        host === "hras.yseq.net" ||
        ((host === "www.yfull.com" || host === "yfull.com") && /^\/m?tree\//.test(url.pathname))
    );
}

async function resolveExternalUrl(href: unknown): Promise<URL> {
    const parsed = safePublicHttpsUrl(href);
    if (!parsed) throw new HttpError(400, "Invalid documentation URL.");
    if (isSampleDerivedLineageUrl(parsed)) {
        // Sample-derived lineage URLs carry the sample's haplogroup: require network consent first,
        // then strictly validate the canonical YFull/HRAS shape.
        await requireNetworkChoice("external");
        const validated = lineageLinkUrl(href);
        if (!validated) throw new HttpError(400, "Invalid documentation URL.");
        return validated;
    }
    return parsed;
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
