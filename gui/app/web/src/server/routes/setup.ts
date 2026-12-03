import type { IncomingMessage, ServerResponse } from "node:http";
import { effectiveNetworkMode, networkAllowed } from "../../../../shared/network-settings.js";
import type { LooseRecord, RunProcess } from "../../../../shared/types.js";
import { saveBundleState } from "../bundle-state.js";
import { isBootstrapLibrary } from "../cli-network-policy.js";
import { HttpError } from "../errors.js";
import { streamNDJSON } from "../ndjson.js";
import { acceptNetworkConsentForSetup, readNetworkSettings } from "../network-settings.js";
import { wrapEmitWithEventLog } from "../setup-event-log.js";
import { runSetup, runUninstall } from "../setup-runner.js";
import { preferredLocales } from "./bundle.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";
import { withCurrentWorkspace } from "./workspace.js";

type StepRunner = typeof runSetup;

export function setupRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/setup/stream": (request, response) => handleStepStream(request, response, context, runSetup),
        "/api/next/setup/stream": (request, response) => {
            if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
            return handleStepStream(request, response, context, runSetup, true);
        },
        "/api/uninstall/stream": (request, response) => handleStepStream(request, response, context, runUninstall),
    };
}

async function handleStepStream(request: IncomingMessage, response: ServerResponse, context: RequestHandlerContext, runner: StepRunner, persist = false) {
    const body = await withCurrentWorkspace(context, () => readBody(request, context), request);
    const setup = runner === runSetup;
    const assertSetupRevision = () => {
        if (setup && (context.setupContextChanging || body.setupRevision !== (context.setupRevision ?? 0))) {
            throw new HttpError(409, "setupBundleChanged");
        }
    };
    assertSetupRevision();
    const setupActivity = body.automatic === true ? "startup-setup" : "external";
    const confirmed = setupActivity === "external" && body.allowLargeDownload === true;
    if (persist && !confirmed) throw new HttpError(400, "Confirm setup downloads first.");
    const checkSetupNetwork = async () => {
        const settings = await readNetworkSettings();
        assertSetupRevision();
        if (!networkAllowed(settings, setupActivity) || (effectiveNetworkMode(settings) === "low" && !confirmed)) {
            throw new HttpError(403, "Setup downloads are not allowed by the Network mode setting.");
        }
    };
    if (setup) {
        await checkSetupNetwork();
        if (setupActivity === "external") await acceptNetworkConsentForSetup();
    }
    const runProcess: RunProcess = setup ? async (executable, args, options) => {
        await checkSetupNetwork();
        assertSetupRevision();
        return context.runProcess(executable, confirmed && isBootstrapLibrary(executable, args) ? [...args, "--allow-large-download"] : args, options);
    } : context.runProcess;
    const bundle = await context.localizedBundleLoader.load(requestedLocale(body, context.defaultLocale), preferredLocales(request.headers["accept-language"]));
    await withCurrentWorkspace(context, () => {
        assertSetupRevision();
        const bundleRoot = context.bundleRoot;
        return streamNDJSON(
            response,
            async (emit, signal) => {
                const log = wrapEmitWithEventLog(emit);
                const result = await runner(bundle.manifest, bundleRoot, runProcess,
                    (event) => persist && event.type === "complete" ? undefined : log(event), bundle.labels ?? {}, signal);
                if (persist) {
                    assertSetupRevision();
                    await saveBundleState({ setupRun: { ...result, completedAt: new Date().toISOString() } }, bundleRoot);
                    await log({ type: "complete", result });
                }
            },
            (error) => ({ type: "complete", result: { status: "failed", results: [], error } }),
        );
    }, request);
}

function requestedLocale(body: LooseRecord, defaultLocale: string | undefined) {
    return Object.hasOwn(body, "locale") ? String(body.locale || "") || undefined : defaultLocale;
}
