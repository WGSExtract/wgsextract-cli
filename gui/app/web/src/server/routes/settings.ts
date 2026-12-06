import { saveBundleState, type BundleStateWriteStage } from "../bundle-state.js";
import { loadConfig, saveConfig } from "../config-store.js";
import { HttpError } from "../errors.js";
import { findConfigEditorControl } from "../manifest-lookup.js";
import { saveNetworkSettings } from "../network-settings.js";
import { configPath } from "../paths.js";
import { optionalString, parseBundleStatePatch, requestObject, requiredNonNegativeInteger, requiredString } from "../request-bodies.js";
import { canUseNextUI, parseAppUI, saveAppUI } from "../ui-preference.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute } from "./json.js";

export function settingsRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/config/load": jsonRoute(context, async (body) => {
            const control = findConfigEditorControl(context.manifest, requiredString(body, "controlID"));
            return loadConfig(control, optionalString(body, "path"), context.bundleRoot);
        }),
        "/api/config/save": jsonRoute(context, async (body) => {
            const control = findConfigEditorControl(context.manifest, requiredString(body, "controlID"));
            return saveConfig(control, optionalString(body, "path"), requestObject(body.values ?? {}, "values"), context.bundleRoot);
        }),
        "/api/network-settings": jsonRoute(context, saveNetworkSettings),
        "/api/ui-preference": jsonRoute(context, async (body) => {
            const ui = parseAppUI(body.ui);
            if (!await canUseNextUI(context)) throw new HttpError(404, "New UI not available");
            return saveAppUI(ui);
        }),
        "/api/state/save": jsonRoute(context, async (body) => {
            const requestedGeneration = requiredNonNegativeInteger(body, "bundleGeneration");
            const assertCurrentBundle = (stage: BundleStateWriteStage = "admit", lockedRoot?: string) => {
                if (
                    (stage === "admit" && context.setupContextChanging) ||
                    requestedGeneration !== (context.bundleGeneration ?? 0) ||
                    (lockedRoot !== undefined && lockedRoot !== context.bundleRoot)
                ) {
                    throw new HttpError(412, "bundleStateStale", "stale_bundle_generation");
                }
            };
            assertCurrentBundle("admit");
            const { bundleRoot, manifest } = context;
            const patch = parseBundleStatePatch(body.state);
            for (const [controlID, requestedPath] of Object.entries(patch.configFilePaths ?? {})) {
                configPath(findConfigEditorControl(manifest, controlID), requestedPath, bundleRoot);
            }
            return saveBundleState(patch, bundleRoot, (stage) => assertCurrentBundle(stage, bundleRoot));
        }),
    };
}
