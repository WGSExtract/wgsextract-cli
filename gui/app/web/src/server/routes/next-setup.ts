import { networkAllowed } from "../../../../shared/network-settings.js";
import { setupStepsForPlatform } from "../../../../shared/setup-platforms.js";
import { runAction } from "../action-runner.js";
import { loadBundleState } from "../bundle-state.js";
import { dataSourceTransform, transformedPayload } from "../data-source-transform.js";
import { HttpError } from "../errors.js";
import { isNumericLoopback } from "../local-job-server-url.js";
import { resolveActionReference, resolveDataSource } from "../manifest-lookup.js";
import { readNetworkSettings } from "../network-settings.js";
import { checkNextTools, type ToolCheckProgress } from "../next-tool-check.js";
import { streamNDJSON } from "../ndjson.js";
import { normalizeContext } from "../paths.js";
import { hasLoopbackRequestHost } from "../request-guard.js";
import { withSetupLock } from "../setup-runner.js";
import { captureBundleSnapshot, preferredLocales } from "./bundle.js";
import type { PostRoutes, RequestHandlerContext, RequestRoute } from "./context.js";
import { jsonRoute, readBody } from "./json.js";

const tools = { pageID: "tools", sectionID: "tool-management", controlID: "tools" };

function localSetup(context: RequestHandlerContext, route: RequestRoute): RequestRoute {
    return (request, response) => {
        if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
        if (![request.socket.localAddress, request.socket.remoteAddress].every(
            (address) => isNumericLoopback(address?.replace(/^::ffff:/i, "") ?? ""),
        ) || !hasLoopbackRequestHost(request)) throw new HttpError(403, "Setup is available on this computer only.");
        return route(request, response);
    };
}

export async function nextToolInventory(
    context: RequestHandlerContext,
    diagnostics: boolean,
    onProgress?: (progress: ToolCheckProgress) => void,
    signal?: AbortSignal,
) {
    const inventory = await checkNextTools(context.jobServer, diagnostics, onProgress, signal);
    if (!diagnostics || inventory.status !== "ok" || !context.manifest.pages?.some((page) => page.id === tools.pageID)) return inventory;
    const source = resolveDataSource(context.manifest, tools);
    const transform = dataSourceTransform(source.transform, "tools");
    if (!transform) return inventory;
    const payload = await transformedPayload(
        "tools", JSON.stringify(inventory.tools.map(({ name }) => name)),
        { ...transform, export: "provenance" }, context.bundleRoot,
    ).catch(() => undefined);
    const metadata = payload?.tools as Record<string, unknown> | undefined;
    return { ...inventory, tools: inventory.tools.map((tool) => ({ ...tool, provenance: metadata?.[tool.name] })) };
}

export function nextSetupRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/next/setup": localSetup(context, jsonRoute(context, async (_body, request) => {
            const snapshot = captureBundleSnapshot(context);
            snapshot.assertCurrent();
            const state = await loadBundleState(snapshot.bundleRoot);
            const bundle = await snapshot.localizedBundleLoader.load(context.defaultLocale, preferredLocales(request.headers["accept-language"]));
            snapshot.assertCurrent();
            return {
                revision: snapshot.setupRevision,
                steps: setupStepsForPlatform(bundle.manifest.setup?.steps ?? []).map(({ id, label }) => ({ id, label })),
                lastRun: state.setupRun?.status,
            };
        })),
        "/api/next/setup/tool/stream": localSetup(context, async (request, response) => {
            const body = await readBody(request, context);
            const toolName = body.tool;
            const install = body.action === "install";
            if (typeof toolName !== "string" || !/^[A-Za-z0-9][\w.-]{0,47}$/.test(toolName) || (!install && body.action !== "remove")) {
                throw new HttpError(400, "Invalid optional tool action.");
            }
            const revision = context.setupRevision ?? 0;
            const assertCurrent = () => {
                if (context.setupContextChanging || body.setupRevision !== revision || revision !== (context.setupRevision ?? 0)) {
                    throw new HttpError(409, "setupBundleChanged");
                }
            };
            const assertConsent = async () => {
                assertCurrent();
                if (install && (body.allowDownload !== true || !networkAllowed(await readNetworkSettings(), "external"))) {
                    throw new HttpError(403, "Tool downloads require confirmation and a Network mode other than Off.");
                }
                assertCurrent();
            };
            await assertConsent();
            const { bundleRoot, manifest } = context;
            const inventory = await checkNextTools(context.jobServer, true);
            const tool = inventory.status === "ok" && inventory.tools.find(({ name, group }) => name === toolName && group === "optional");
            if (!tool || !(install ? tool.canInstall : tool.canUninstall)) {
                throw new HttpError(409, "This tool action is no longer available. Check installed tools again.");
            }
            if (install && tool.licenseAcceptanceRequired && (!tool.license || body.acceptLicense !== true ||
                body.licenseURL !== tool.license.url)) {
                throw new HttpError(403, "Review and accept the current tool license before installing.");
            }
            const actionID = !install ? "tool-uninstall" : tool.licenseAcceptanceRequired ? "tool-install-licensed" : "tool-install";
            const action = resolveActionReference(manifest, { ...tools, actionID });
            await assertConsent();
            await streamNDJSON(response, (emit, signal) => withSetupLock(bundleRoot, async () => {
                await runAction(action, normalizeContext({ rowValues: { tool: toolName } }, bundleRoot), signal, bundleRoot,
                    async (executable, args, options) => {
                        await assertConsent();
                        signal.throwIfAborted();
                        return context.runProcess(executable, args, options);
                    }, emit);
            }), (error) => ({ type: "error", error }));
        }),
        "/api/next/setup/job-server": localSetup(context, jsonRoute(context, async () => ({
            log: context.jobServer?.startupLog?.() ?? [],
        }))),
    };
}
