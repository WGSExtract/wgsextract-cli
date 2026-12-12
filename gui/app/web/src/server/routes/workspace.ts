import type { IncomingMessage } from "node:http";
import { errorMessage, HttpError } from "../errors.js";
import { streamNDJSON } from "../ndjson.js";
import { optionalString, requestObject, requiredString } from "../request-bodies.js";
import { launchExternalProcess, systemOpener, type LaunchExternalProcess } from "../system-browser.js";
import { computeStorageSummary } from "../storage-usage.js";
import { assertCurrentUsersWorkspace, workspaceMoveRevision } from "../users-workspace.js";
import { withWorkspaceMove, withWorkspaceUse } from "../workspace-activity.js";
import type { WorkspaceMoveTarget } from "../workspace-move.js";
import { LinkedMoveFolderError } from "../workspace-move-guard.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { assertCurrentBundleGeneration, jsonRoute, readBody } from "./json.js";

export async function assertCurrentWorkspace(context: RequestHandlerContext, request?: IncomingMessage) {
    await assertCurrentUsersWorkspace(context.manifest, context.bundleRoot);
    const revision = await workspaceMoveRevision(context.manifest);
    const client = request?.headers["x-wgse-workspace-revision"];
    if ((context.workspaceMoveRevision !== undefined && context.workspaceMoveRevision !== revision) ||
        (client !== undefined && client !== revision)) {
        throw new HttpError(409, "workspaceMoveStale");
    }
    return revision;
}

export function withCurrentWorkspace<T>(context: RequestHandlerContext, run: () => Promise<T>, request?: IncomingMessage) {
    return withWorkspaceUse(async () => {
        await assertCurrentWorkspace(context, request);
        return run();
    });
}

export function workspaceRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/open-bundle-workspace": jsonRoute(context, async () => {
            await openPath(context.bundleRoot, context.launchExternalProcess);
            return { ok: true };
        }),
        "/api/storage/summary": jsonRoute(context, async () => computeStorageSummary(context.manifest, context.bundleRoot)),
        "/api/workspace-location/move": async (request, response) => {
            const body = await readBody(request, context);
            const selected = optionalString(body, "folder");
            const folder = selected?.trim() ? selected : null;
            const controlID = optionalString(body, "controlID");
            const key = optionalString(body, "key");
            if (Boolean(controlID) !== Boolean(key) || (body.expected !== undefined && (!controlID || !key))) {
                throw new HttpError(400, "Invalid workspace move target.");
            }
            const expected = body.expected === undefined ? undefined : requestObject(body.expected, "expected");
            const target: WorkspaceMoveTarget = { folder, ...(controlID && key ? { setting: { controlID, key,
                ...(expected && { expected: {
                    path: requiredString(expected, "path"), target: requiredString(expected, "target"),
                    value: requiredString(expected, "value"),
                } }),
            } } : {}) };
            // The app's own startup preload is not a running command; wait for it instead of refusing the move as busy.
            await context.localizedBundleLoader.preloaded?.catch(() => undefined);
            await streamNDJSON(
                response,
                (emit, signal) => withWorkspaceMove(async () => {
                    await assertCurrentWorkspace(context, request);
                    assertCurrentBundleGeneration(context, request);
                    const remainingSource = await context.moveWorkspace(target, emit, signal);
                    context.workspaceMoveRevision = await workspaceMoveRevision(context.manifest);
                    await emit({ type: "complete", ...(remainingSource ? { remainingSource } : {}) });
                }),
                (error, cause) => ({
                    type: "error",
                    error,
                    ...(cause instanceof LinkedMoveFolderError ? { linkedFolder: { link: cause.link, target: cause.target } } : {}),
                }),
            );
        },
    };
}

async function openPath(filePath: string, launchExternal: LaunchExternalProcess = launchExternalProcess) {
    try {
        await launchExternal(systemOpener(), [filePath], {
            cwd: filePath,
            env: process.env,
            explorer: process.platform === "win32",
            showWindow: true,
            failureMessage: () => "Could not open the bundle workspace.",
        });
    }
    catch (error) {
        if (error instanceof HttpError) throw error;
        throw new HttpError(500, errorMessage(error) || "Could not open the bundle workspace.");
    }
}
