import type { IncomingMessage, ServerResponse } from "node:http";
import type { LooseRecord } from "../../../../shared/types.js";
import { json, readJSONBody } from "../http.js";
import { requestObject } from "../request-bodies.js";
import type { RequestHandlerContext } from "./context.js";

type JSONHandler = (body: LooseRecord, request: IncomingMessage) => Promise<unknown>;

export function jsonRoute(context: RequestHandlerContext, handler: JSONHandler) {
    return async (request: IncomingMessage, response: ServerResponse) => {
        json(response, await handler(await readBody(request, context), request));
    };
}

export async function readBody(request: IncomingMessage, context: RequestHandlerContext) {
    return requestObject(await readJSONBody(request, context.maxBodyBytes));
}
