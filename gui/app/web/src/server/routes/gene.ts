import { certificationEvidenceUrl } from "../../../../shared/command-certification.js";
import { resultDocumentSpecFor } from "../../../../shared/result-document.js";
import type { ActionEvent } from "../action-runner.js";
import { HttpError } from "../errors.js";
import { openGeneIobio } from "../gene-iobio.js";
import { genePagePrerequisites, installGenePagePrerequisite, openGenePage } from "../gene-page.js";
import { json } from "../http.js";
import { streamNDJSON } from "../ndjson.js";
import { requiredString } from "../request-bodies.js";
import type { ResultPaths } from "../result-paths.js";
import { openSystemBrowser } from "../system-browser.js";
import { requireViewerLoopback } from "../viewer-files.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";

export function geneRoutes(context: RequestHandlerContext, resultPaths: ResultPaths): PostRoutes {
    return {
        "/api/gene/open": async (request, response) => {
            // It runs the CLI on local paths, so only this computer may ask, as with the viewer.
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const controller = new AbortController();
            const close = () => {
                if (!response.writableFinished) controller.abort();
            };
            response.once("close", close);
            try {
                json(response, await openGenePage(body, context, resultPaths, controller.signal));
            } finally {
                response.off("close", close);
            }
        },
        "/api/gene/iobio/open": async (request, response) => {
            requireViewerLoopback(request);
            json(response, await openGeneIobio(await readBody(request, context), context.openBrowser));
        },
        "/api/certification/open": async (request, response) => {
            requireViewerLoopback(request);
            const url = certificationEvidenceUrl(requiredString(await readBody(request, context), "command"));
            if (!url) throw new HttpError(404, "Unknown certification command.");
            await (context.openBrowser ?? openSystemBrowser)(url);
            json(response, { ok: true });
        },
        "/api/gene/prerequisites": async (request, response) => {
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            json(response, await genePagePrerequisites(body, context));
        },
        "/api/gene/prerequisites/install/stream": async (request, response) => {
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const id = requiredString(body, "id");
            await streamNDJSON(
                response,
                (emit, signal) => installGenePagePrerequisite(
                    body, id, context, signal,
                    (event: ActionEvent) => {
                        if (event.type === "complete") {
                            resultPaths.remember(event.result.resultDocument, context.bundleRoot);
                        }
                        return emit(event);
                    },
                    (installAction) => resultDocumentSpecFor(context.manifest, installAction),
                ),
                (error) => ({ type: "error", error }),
            );
        },
    };
}
