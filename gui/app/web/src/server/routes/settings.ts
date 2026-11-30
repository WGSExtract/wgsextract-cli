import { saveBundleState } from "../bundle-state.js";
import { loadConfig, saveConfig } from "../config-store.js";
import { findConfigEditorControl } from "../manifest-lookup.js";
import { saveNetworkSettings } from "../network-settings.js";
import { configPath } from "../paths.js";
import { optionalString, parseBundleStatePatch, requestObject, requiredString } from "../request-bodies.js";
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
        "/api/state/save": jsonRoute(context, async (body) => {
            const patch = parseBundleStatePatch(body.state);
            for (const [controlID, requestedPath] of Object.entries(patch.configFilePaths ?? {})) {
                configPath(findConfigEditorControl(context.manifest, controlID), requestedPath, context.bundleRoot);
            }
            return saveBundleState(patch, context.bundleRoot);
        }),
    };
}
