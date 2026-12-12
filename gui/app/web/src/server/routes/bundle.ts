import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { bundleArchiveFormat } from "../bundle-archive.js";
import { loadLocaleOptions } from "../bundle-loader.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { readNetworkSettings } from "../network-settings.js";
import { canonicalAllowedFolder } from "../next-allowed-roots.js";
import { resolveNextLocalPath } from "../next-local-path.js";
import { browserPicker, normalizePathPickerKind, pickPath } from "../path-picker.js";
import { requiredString } from "../request-bodies.js";
import { remoteAccessSuppressedError } from "../request-guard.js";
import { canUseNextUI, savedAppUI } from "../ui-preference.js";
import { usersWorkspaceFor, usersWorkspaceLocationInfo } from "../users-workspace.js";
import { browserPathOptions, selectedBrowsePath, typedPickerPath } from "./browser-path-picker.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute, readBody } from "./json.js";
import { assertCurrentWorkspace, withCurrentWorkspace } from "./workspace.js";

type ManifestResponse = Record<string, unknown> & { appVersion?: string; appVersionDev?: boolean; autoRunSetup?: boolean };

const maxRememberedPicks = 16;
type BundlePick = { mode: "native" } | { mode: "manual"; selection: string } | { mode: "scoped"; selection: unknown };

export function bundleRoutes(context: RequestHandlerContext): PostRoutes {
    // Record how the server accepted the pick, independently of any later load request.
    const pickedBundlePaths = new Map<string, BundlePick>();
    return {
        "/api/path/pick": async (request, response) => {
            const body = await readBody(request, context);
            const controller = new AbortController();
            const abort = () => {
                if (!response.writableFinished) controller.abort();
            };
            response.once("close", abort);
            if (response.destroyed) abort();
            try {
                const kind = normalizePathPickerKind(body.kind);
                const newRoot = body.newRoot === true && kind === "directory";
                const options = browserPathOptions(context, request, newRoot);
                const defaultPath = typeof body.defaultPath === "string" ? resolveNextLocalPath(body.defaultPath) : body.defaultPath;
                let bundlePick: BundlePick = { mode: "native" };
                const result = body.selection === undefined
                    ? await pickPath({ kind, title: body.title, defaultPath, multiple: body.multiple, bundleRoot: context.bundleRoot, signal: controller.signal, ...options })
                    : await withCurrentWorkspace(context, async () => {
                        const picker = browserPicker(options);
                        if (!picker) throw new HttpError(400, "Use the native picker for this request.");
                        const selections = Array.isArray(body.selection) ? body.selection : [body.selection];
                        if (!selections.length || selections.length > 100 ||
                            (selections.length > 1 && (kind !== "file" || body.multiple !== true))) {
                            throw new HttpError(400, "Invalid number of picker selections.");
                        }
                        const paths: string[] = [];
                        for (const selection of selections) {
                            if (picker === "manual") {
                                const typed = requiredString({ selection }, "selection");
                                paths.push(await typedPickerPath(typed, kind));
                                bundlePick = { mode: "manual", selection: typed };
                            } else {
                                paths.push(await selectedBrowsePath(context, selection, kind));
                                bundlePick = { mode: "scoped", selection };
                            }
                        }
                        const selected = paths.join("\n");
                        if (kind === "bundle" && !isBundleFile(selected, bundlePick.mode)) throw new HttpError(400, "Choose a bundle manifest or archive.");
                        return { kind, path: selected, cancelled: false as const, ...(body.multiple === true ? { paths } : {}) };
                    }, request);
                if ("picker" in result || result.cancelled) {
                    json(response, result);
                    return;
                }
                if (newRoot) {
                    json(response, { ...result, canonicalPath: await canonicalAllowedFolder(result.path) });
                    return;
                }
                if ((bundlePick.mode === "native" && result.kind === "directory") || (result.kind === "bundle" && isBundleFile(result.path, bundlePick.mode))) {
                    pickedBundlePaths.set(result.path, bundlePick);
                    for (const stale of [...pickedBundlePaths.keys()].slice(0, -maxRememberedPicks)) {
                        pickedBundlePaths.delete(stale);
                    }
                }
                json(response, result);
            } finally {
                response.off("close", abort);
            }
        },
        "/api/bundle/load": jsonRoute(context, async (body) => {
            const requested = requiredString(body, "path");
            const pick = pickedBundlePaths.get(requested);
            if (!pick) throw new HttpError(403, "Bundles can only be loaded from a path chosen in the file dialog.");
            pickedBundlePaths.delete(requested);
            const current = pick.mode === "scoped" ? await selectedBrowsePath(context, pick.selection, "bundle")
                : pick.mode === "manual" ? await typedPickerPath(pick.selection, "bundle") : requested;
            if (current !== requested) throw new HttpError(403, "The bundle selection changed. Choose it again.");
            return context.loadBundle(current);
        }),
        "/api/shutdown": jsonRoute(context, async () => {
            setTimeout(() => context.shutdown("apiShutdown"), 0).unref();
            return { ok: true };
        }),
    };
}

function isBundleFile(file: string, mode: BundlePick["mode"]) {
    const name = path.basename(file);
    // The loader opens the literal manifest.json, which must be the file checked by the browse guard.
    return (mode === "scoped" ? name : name.toLowerCase()) === "manifest.json" || bundleArchiveFormat(file) !== null;
}

/** Captures the active bundle context before async reads and rejects with 409 if a switch starts or completes. */
export function captureBundleSnapshot(context: RequestHandlerContext) {
    const { bundleRoot, manifest, localizedBundleLoader, jobServer, workspaceMoveRevision } = context;
    const setupRevision = context.setupRevision ?? 0;
    const bundleGeneration = context.bundleGeneration ?? 0;
    const assertCurrent = () => {
        if (
            context.setupContextChanging ||
            context.bundleRoot !== bundleRoot ||
            (context.setupRevision ?? 0) !== setupRevision ||
            (context.bundleGeneration ?? 0) !== bundleGeneration
        ) {
            throw new HttpError(409, "setupBundleChanged");
        }
    };
    return {
        bundleRoot,
        manifest,
        localizedBundleLoader,
        jobServer,
        workspaceMoveRevision,
        setupRevision,
        bundleGeneration,
        assertCurrent,
    };
}

export async function serveBundleInfo(
    url: URL,
    request: IncomingMessage,
    response: ServerResponse,
    context: RequestHandlerContext,
    isSuppressed?: () => boolean,
) {
    if (url.pathname === "/api/locales") {
        const locales = await loadLocaleOptions(context.repoRoot, context.bundleRoot);
        if (isSuppressed?.()) throw remoteAccessSuppressedError();
        json(response, locales);
        return true;
    }
    if (url.pathname === "/api/network-settings") {
        json(response, await readNetworkSettings());
        return true;
    }
    if (url.pathname === "/api/manifest") {
        const snapshot = captureBundleSnapshot(context);
        snapshot.assertCurrent();
        const before = await assertCurrentWorkspace(context);
        const locale = url.searchParams.has("locale") ? url.searchParams.get("locale") || undefined : context.defaultLocale;
        const loaded = await snapshot.localizedBundleLoader.load(locale, preferredLocales(request.headers["accept-language"]));
        if (before !== await assertCurrentWorkspace(context)) throw new HttpError(409, "workspaceMoveStale");
        const body = {
            ...withAutoRunSetup(withAppVersion(loaded, context.appVersion, context.appVersionDev)),
            networkSettings: await readNetworkSettings(),
            ...(await canUseNextUI(context) ? { uiPreference: await savedAppUI() } : {}),
            workspaceLocation: await usersWorkspaceLocationInfo(snapshot.manifest, usersWorkspaceFor(snapshot.bundleRoot)),
            workspaceMoveRevision: before,
            setupRevision: snapshot.setupRevision,
            bundleGeneration: snapshot.bundleGeneration,
        };
        snapshot.assertCurrent();
        json(response, context.enableDevReload ? { ...body, devReload: true, ...(context.devReloadId ? { devReloadId: context.devReloadId } : {}) } : body);
        return true;
    }
    return false;
}

function withAppVersion(bundle: ManifestResponse, appVersion: unknown, dev = false): ManifestResponse {
    const version = String(appVersion ?? "").trim();
    return version ? { ...bundle, appVersion: version, ...(dev ? { appVersionDev: true } : {}) } : bundle;
}

function withAutoRunSetup(bundle: ManifestResponse): ManifestResponse {
    const raw = String(process.env.WGSEXTRACT_GUI_AUTO_RUN_SETUP ?? "").trim().toLowerCase();
    return ["1", "true", "yes", "on"].includes(raw) ? { ...bundle, autoRunSetup: true } : bundle;
}

export function preferredLocales(header: string | string[] | undefined) {
    return String(Array.isArray(header) ? header.join(",") : header ?? "")
        .split(",")
        .map((entry, index) => {
            const [tag = "", ...params] = entry.split(";").map((part) => part.trim());
            const qParam = params.find((part) => part.toLowerCase().startsWith("q="));
            const q = qParam ? Number(qParam.slice(2)) : 1;
            return { tag, q: Number.isFinite(q) ? q : 0, index };
        })
        .filter(({ tag, q }) => Boolean(tag) && tag !== "*" && q > 0)
        .sort((left, right) => right.q - left.q || left.index - right.index)
        .map(({ tag }) => tag);
}
