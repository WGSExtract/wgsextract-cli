import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { bundleArchiveFormat } from "../bundle-archive.js";
import { loadLocaleOptions } from "../bundle-loader.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { readNetworkSettings } from "../network-settings.js";
import { resolveNextLocalPath } from "../next-local-path.js";
import { pickPath } from "../path-picker.js";
import { requiredString } from "../request-bodies.js";
import { remoteAccessSuppressedError } from "../request-guard.js";
import { canUseNextUI, savedAppUI } from "../ui-preference.js";
import { usersWorkspaceFor, usersWorkspaceLocationInfo } from "../users-workspace.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute } from "./json.js";
import { assertCurrentWorkspace } from "./workspace.js";

type ManifestResponse = Record<string, unknown> & { appVersion?: string; appVersionDev?: boolean; autoRunSetup?: boolean };

const maxRememberedPicks = 16;

export function bundleRoutes(context: RequestHandlerContext): PostRoutes {
    // Bundles can only be loaded from folders the user picked in a native dialog during this session.
    const pickedBundlePaths = new Set<string>();
    return {
        "/api/path/pick": jsonRoute(context, async (body) => {
            const defaultPath = typeof body.defaultPath === "string" ? resolveNextLocalPath(body.defaultPath) : body.defaultPath;
            const result = await pickPath({ kind: body.kind, title: body.title, defaultPath, multiple: body.multiple, bundleRoot: context.bundleRoot, nativePicker: context.nativePicker });
            if (!result.cancelled && (result.kind === "directory" || path.basename(result.path).toLowerCase() === "manifest.json" || bundleArchiveFormat(result.path) != null)) {
                pickedBundlePaths.add(result.path);
                for (const stale of [...pickedBundlePaths].slice(0, -maxRememberedPicks)) {
                    pickedBundlePaths.delete(stale);
                }
            }
            return result;
        }),
        "/api/bundle/load": jsonRoute(context, async (body) => {
            const requested = requiredString(body, "path");
            if (!pickedBundlePaths.delete(requested)) {
                throw new HttpError(403, "Bundles can only be loaded from a path chosen in the file dialog.");
            }
            return context.loadBundle(requested);
        }),
        "/api/shutdown": jsonRoute(context, async () => {
            setTimeout(() => context.shutdown("apiShutdown"), 0).unref();
            return { ok: true };
        }),
    };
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
