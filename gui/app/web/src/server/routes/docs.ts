import { diagnosticDocUrl } from "../../../../shared/docs-links.js";
import { learnDocUrl } from "../../../../shared/learn-doc-links.js";
import { lineageLinkUrl } from "../../../../shared/lineage-links.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { openSystemBrowser } from "../system-browser.js";
import { requireViewerLoopback } from "../viewer-files.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";

export function allowedExternalUrl(href: unknown): URL | undefined {
    return diagnosticDocUrl(href) ?? learnDocUrl(href) ?? lineageLinkUrl(href);
}

export function docsRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/next/docs/link": async (request, response) => {
            const { url: href } = await readBody(request, context);
            const url = allowedExternalUrl(href);
            if (!url) throw new HttpError(400, "Invalid documentation URL.");
            json(response, { href: url.href });
        },
        "/api/docs/open": async (request, response) => {
            requireViewerLoopback(request);
            const { url: href } = await readBody(request, context);
            const url = allowedExternalUrl(href);
            if (!url) throw new HttpError(400, "Invalid documentation URL.");
            await (context.openBrowser ?? openSystemBrowser)(url);
            json(response, { ok: true });
        },
    };
}
