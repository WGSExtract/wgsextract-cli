import type { IncomingMessage, ServerResponse } from "node:http";
import { effectiveNetworkMode, networkAllowed } from "../../../../shared/network-settings.js";
import type { LooseRecord, RunProcess } from "../../../../shared/types.js";
import { isBootstrapLibrary } from "../cli-network-policy.js";
import { saveBundleState } from "../bundle-state.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { streamNDJSON } from "../ndjson.js";
import { acceptNetworkConsentForSetup, readNetworkSettings } from "../network-settings.js";
import { wrapEmitWithEventLog } from "../setup-event-log.js";
import { reportEnvironment, setupProblemReportURL } from "../setup-problem-report.js";
import { runSetup, runUninstall } from "../setup-runner.js";
import { openSystemBrowser } from "../system-browser.js";
import { requireViewerLoopback } from "../viewer-files.js";
import { preferredLocales } from "./bundle.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";
import { withCurrentWorkspace } from "./workspace.js";

type StepRunner = typeof runSetup;

export function setupRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/setup/stream": (request, response) => handleStepStream(request, response, context, runSetup),
        "/api/uninstall/stream": (request, response) => handleStepStream(request, response, context, runUninstall),
        "/api/setup/report-problem": async (request, response) => {
            requireViewerLoopback(request);
            const body = await readBody(request, context);
            const manifest = context.manifest;
            const url = setupProblemReportURL(manifest.setup?.problemReport, {
                title: String(body.title ?? ""),
                details: String(body.details ?? ""),
            }, {
                ...reportEnvironment(),
                appVersion: context.appVersion,
                bundleVersion: typeof manifest.version === "string" ? manifest.version : undefined,
            });
            if (!url) throw new HttpError(404, "This app has no place to report setup problems.");
            await (context.openBrowser ?? openSystemBrowser)(new URL(url));
            json(response, { ok: true });
        },
    };
}

async function handleStepStream(request: IncomingMessage, response: ServerResponse, context: RequestHandlerContext, runner: StepRunner) {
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
                const summary = await runner(bundle.manifest, bundleRoot, runProcess, wrapEmitWithEventLog(emit), bundle.labels ?? {}, signal);
                if (setup && body.persistResult === true && !signal.aborted) {
                    const assertPersistCurrent = (stage: "admit" | "commit" = "admit") => {
                        if (
                            (stage === "admit" && context.setupContextChanging) ||
                            body.setupRevision !== (context.setupRevision ?? 0) ||
                            bundleRoot !== context.bundleRoot
                        ) {
                            throw new HttpError(409, "setupBundleChanged");
                        }
                    };
                    assertPersistCurrent("admit");
                    const results = summary.results.map(({ id, label, status, exitCode, durationMs }) => ({ id, label, status, exitCode, durationMs }));
                    await saveBundleState({ setupRun: { status: summary.status, results, completedAt: new Date().toISOString() } }, bundleRoot, assertPersistCurrent);
                }
            },
            (error) => ({ type: "complete", result: { status: "failed", results: [], error } }),
        );
    }, request);
}

function requestedLocale(body: LooseRecord, defaultLocale: string | undefined) {
    return Object.hasOwn(body, "locale") ? String(body.locale || "") || undefined : defaultLocale;
}
