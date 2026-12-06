import type { IncomingMessage, ServerResponse } from "node:http";
import type { LooseRecord } from "../../../../shared/types.js";
import { HttpError } from "../errors.js";
import { json, readJSONBody } from "../http.js";
import { requestObject } from "../request-bodies.js";
import type { RequestHandlerContext } from "./context.js";

export const bundleGenerationHeader = "x-wgse-bundle-generation";

export const bundleGenerationExemptRoutes = new Set([
    "/api/bundle/load",
    "/api/network-settings",
    "/api/ui-preference",
    "/api/shutdown",
    "/api/run/stop",
    "/api/run/detach",
    "/api/viewer/close",
    "/api/docs/open",
    "/api/next/docs/link",
    "/api/certification/open",
    "/api/gene/iobio/open",
    "/api/remote-access/login",
    "/api/remote-access/logout",
    "/api/remote-access/config",
    "/api/remote-access/sessions/revoke",
]);

/** Rejects bundle-bound requests carrying a stale `x-wgse-bundle-generation` header (or arriving mid-switch). */
export function assertCurrentBundleGeneration(context: RequestHandlerContext, request?: IncomingMessage, pathname?: string) {
    const routePath = pathname ?? (request?.url ? new URL(request.url, "http://localhost").pathname : "");
    if (bundleGenerationExemptRoutes.has(routePath)) {
        return;
    }
    const raw = request?.headers[bundleGenerationHeader];
    if (raw === undefined) {
        return;
    }
    const header = Array.isArray(raw) ? raw[0] : raw;
    if (typeof header !== "string" || !/^(0|[1-9]\d*)$/.test(header)) {
        throw new HttpError(400, "Invalid bundle generation header.");
    }
    const requestedGeneration = Number(header);
    if (context.setupContextChanging || requestedGeneration !== (context.bundleGeneration ?? 0)) {
        throw new HttpError(412, "bundleStateStale", "stale_bundle_generation");
    }
}

type JSONHandler = (body: LooseRecord, request: IncomingMessage) => Promise<unknown>;

export function jsonRoute(context: RequestHandlerContext, handler: JSONHandler) {
    return async (request: IncomingMessage, response: ServerResponse) => {
        json(response, await handler(await readBody(request, context), request));
    };
}

export async function readBody(request: IncomingMessage, context: RequestHandlerContext) {
    const body = requestObject(await readJSONBody(request, context.maxBodyBytes));
    assertCurrentBundleGeneration(context, request);
    return body;
}
