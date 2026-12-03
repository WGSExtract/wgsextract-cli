import { diagnosticDocUrl } from "../../../../shared/docs-links.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { openSystemBrowser } from "../system-browser.js";
import { requireViewerLoopback } from "../viewer-files.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";

export function docsRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/docs/open": async (request, response) => {
            requireViewerLoopback(request);
            const url = diagnosticDocUrl((await readBody(request, context)).url);
            if (!url) throw new HttpError(400, "Invalid troubleshooting guide URL.");
            await (context.openBrowser ?? openSystemBrowser)(url);
            json(response, { ok: true });
        },
    };
}
