import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { isViewerBuild } from "../../../../shared/viewer-rows.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { requireNetworkChoice } from "../network-settings.js";
import { appSupportDirectory } from "../paths.js";
import { browserPicker, pickPath } from "../path-picker.js";
import { RemoteViewer } from "../remote-viewer.js";
import { RemoteViewerConnection } from "../remote-viewer-connection.js";
import { isLocalDesktopRequest } from "../request-guard.js";
import { optionalString, requiredString } from "../request-bodies.js";
import { requireViewerLoopback, ViewerFiles } from "../viewer-files.js";
import { openContextViewer } from "../viewer-context.js";
import { lookupViewerRsid } from "../viewer-rsids.js";
import { checkLibraryTracks, openLibraryViewer, viewerLibraries } from "../viewer-session.js";
import { browserPathOptions, selectedBrowsePath, typedPickerPath } from "./browser-path-picker.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute, readBody } from "./json.js";
import { withCurrentWorkspace } from "./workspace.js";

export function viewerRoutes(context: RequestHandlerContext) {
    const viewerFiles = new ViewerFiles();
    const remoteViewer = new RemoteViewer(new RemoteViewerConnection(
        context.remoteViewerConfigFile ?? path.join(appSupportDirectory(), "RemoteViewer", "config.toml"),
    ));
    const requireRemoteViewer = () => {
        if (context.manifest.id !== "wgs-extract") throw new HttpError(403, "remoteUnavailable");
    };
    const post: PostRoutes = {
        "/api/viewer/open-context": async (request, response) => {
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const controller = new AbortController();
            const abort = () => controller.abort();
            response.once("close", abort);
            try {
                if (response.destroyed) return;
                const opened = await openContextViewer(body, context, viewerFiles, controller.signal);
                if (response.destroyed) {
                    if ("id" in opened) viewerFiles.revoke(opened.id);
                    return;
                }
                json(response, opened);
            } finally {
                response.off("close", abort);
            }
        },
        "/api/viewer/open": async (request, response) => {
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const tracks = body.tracks ?? [];
            if (!Array.isArray(tracks) || tracks.some((track) => typeof track !== "string" || !track.trim() || track.length > 4096)) {
                throw new HttpError(400, "Viewer tracks must be local file paths.");
            }
            if (tracks.length > 16) {
                json(response, { problem: "trackLimit" });
                return;
            }
            const build = body.build;
            if (build !== undefined && !isViewerBuild(build)) {
                throw new HttpError(400, "Viewer build must be hg19 or hg38.");
            }
            json(response, await openLibraryViewer(requiredString(body, "path"), optionalString(body, "locus") ?? "", context, viewerFiles, tracks, build));
        },
        "/api/viewer/check": async (request, response) => {
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const paths = body.paths;
            if (!Array.isArray(paths) || paths.length > 16 || paths.some((file) => typeof file !== "string" || !file.trim() || file.length > 4096)) {
                throw new HttpError(400, "Viewer checks take up to 16 local file paths.");
            }
            json(response, { tracks: await checkLibraryTracks(paths, context) });
        },
        "/api/viewer/close": jsonRoute(context, async (body) => {
            viewerFiles.revoke(requiredString(body, "id"));
            remoteViewer.revoke(requiredString(body, "id"));
            return { ok: true };
        }),
        "/api/viewer/rsid": async (request, response) => {
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const id = requiredString(body, "id");
            const rsid = requiredString(body, "rsid");
            const library = await viewerLibraries(context);
            const index = viewerFiles.rsidIndexFor(id, library.key);
            if (!index) {
                json(response, { problem: "rsidSearchUnavailable" });
                return;
            }
            json(response, await lookupViewerRsid(index, rsid, library.referenceRoots));
        },
        "/api/viewer/remote/status": jsonRoute(context, async () => {
            requireRemoteViewer();
            return remoteViewer.connection.status();
        }),
        "/api/viewer/remote/import": async (request, response) => {
            requireRemoteViewer();
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const options = browserPathOptions(context, request);
            const title = requiredString(body, "title");
            // Importing credentials must stay local, including when the client browses before importing.
            if (!isLocalDesktopRequest(request)) throw new HttpError(403, "Viewer import is only available on this computer.");
            const picker = browserPicker(options);
            if (body.selection === undefined && picker) {
                json(response, { picker });
                return;
            }
            const owner = requiredString(body, "requestID");
            const generation = remoteViewer.beginImport(owner);
            const controller = new AbortController();
            const close = () => {
                if (!response.writableFinished) {
                    controller.abort();
                    remoteViewer.connection.cancelImport(owner);
                }
            };
            response.once("close", close);
            try {
                if (response.destroyed) throw new HttpError(409, "remoteConnectionChanged");
                const picked = body.selection === undefined ? await pickPath({ kind: "file", title, signal: controller.signal, ...options }) : undefined;
                if (picked && "picker" in picked) {
                    json(response, picked);
                    return;
                }
                const file = picked && !picked.cancelled ? picked.path
                    : picker === "browse" && body.selection !== undefined ? await selectedBrowsePath(context, body.selection, "file")
                    : picker === "manual" && body.selection !== undefined ? await typedPickerPath(requiredString(body, "selection"), "file")
                    : undefined;
                if (!file) {
                    json(response, await remoteViewer.connection.status());
                    return;
                }
                if (!picked && path.extname(file).toLowerCase() !== ".toml") throw new HttpError(400, "remoteConfigurationInvalid");
                const status = await remoteViewer.connection.import(file, generation);
                json(response, status);
            } finally {
                response.off("close", close);
                remoteViewer.connection.finishImport(owner);
            }
        },
        "/api/viewer/remote/forget": jsonRoute(context, async () => {
            requireRemoteViewer();
            remoteViewer.revokeAll();
            await remoteViewer.connection.forget();
            return {};
        }),
        "/api/viewer/remote/open": async (request, response) => {
            requireRemoteViewer();
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const controller = new AbortController();
            const close = () => {
                if (!response.writableFinished) controller.abort();
            };
            response.once("close", close);
            if (response.destroyed) controller.abort();
            try {
                json(response, await remoteViewer.open(requiredString(body, "requestID"), requiredString(body, "id"),
                    requiredString(body, "path"), requiredString(body, "index"), requiredString(body, "reference"),
                    requiredString(body, "locus"), body.confirmed === true, controller.signal));
            } finally {
                response.off("close", close);
            }
        },
    };

    return {
        post,
        async serveRemoteData(request: IncomingMessage, response: ServerResponse, pathname: string) {
            await requireNetworkChoice("external");
            await remoteViewer.serve(request, response, pathname);
        },
        async serveLocalData(request: IncomingMessage, response: ServerResponse, pathname: string) {
            requireViewerLoopback(request);
            await withCurrentWorkspace(context, async () => {
                const library = await viewerLibraries(context);
                await viewerFiles.serve(request, response, pathname, library.roots, library.key);
            });
        },
    };
}
