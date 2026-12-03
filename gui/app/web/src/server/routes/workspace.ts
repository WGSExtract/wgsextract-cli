import type { IncomingMessage } from "node:http";
import type { RunProcess } from "../../../../shared/types.js";
import { HttpError } from "../errors.js";
import { streamNDJSON } from "../ndjson.js";
import { optionalString } from "../request-bodies.js";
import { systemOpener } from "../result-paths.js";
import { computeStorageSummary } from "../storage-usage.js";
import { assertCurrentUsersWorkspace, workspaceMoveRevision } from "../users-workspace.js";
import { withWorkspaceMove, withWorkspaceUse } from "../workspace-activity.js";
import type { WorkspaceMoveTarget } from "../workspace-move.js";
import { LinkedMoveFolderError } from "../workspace-move-guard.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute, readBody } from "./json.js";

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
            await openPath(context.bundleRoot, context.runProcess);
            return { ok: true };
        }),
        "/api/storage/summary": jsonRoute(context, async (body) => {
            const rawFolders = body.folders && typeof body.folders === "object" && !Array.isArray(body.folders)
                ? body.folders as Record<string, unknown>
                : {};
            const folders = Object.fromEntries(
                Object.entries(rawFolders).filter(([, value]) => typeof value === "string") as [string, string][],
            );
            return computeStorageSummary(context.bundleRoot, folders);
        }),
        "/api/workspace-location/move": async (request, response) => {
            const body = await readBody(request, context);
            const folder = optionalString(body, "folder")?.trim() || null;
            const controlID = optionalString(body, "controlID");
            const key = optionalString(body, "key");
            const target: WorkspaceMoveTarget = { folder, ...(controlID && key ? { setting: { controlID, key } } : {}) };
            // The app's own startup preload is not a running command; wait for it instead of refusing the move as busy.
            await context.localizedBundleLoader.preloaded?.catch(() => undefined);
            await streamNDJSON(
                response,
                (emit, signal) => withWorkspaceMove(async () => {
                    await assertCurrentWorkspace(context, request);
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

async function openPath(filePath: string, runProcess: RunProcess) {
    await runProcess(systemOpener(), [filePath], { cwd: filePath, env: process.env });
}
