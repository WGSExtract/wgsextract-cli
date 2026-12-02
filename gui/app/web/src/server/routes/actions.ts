import type { LooseRecord } from "../../../../shared/types.js";
import { multiPathControlsFromManifest } from "../../../../shared/rendering.js";
import { resultDocumentSpecFor } from "../../../../shared/result-document.js";
import { evaluatePrecheck, evaluateSetupInstallSizePrecheck, fileStateValues, runDataSource, type ActionEvent } from "../action-runner.js";
import { actionWithForce, findExistingOutput } from "../existing-output.js";
import { JobSubmissionUnknown, runActionPreferringServer } from "../job-server-action.js";
import { LiveJobResultCards, newJobSummary, readJobResultCard, rememberJob } from "../job-history.js";
import { lastResultDocumentPaths, rememberLastResultDocument } from "../last-result-documents.js";
import { locationKey, resolveActionReference, resolveDataSource } from "../manifest-lookup.js";
import { streamNDJSON } from "../ndjson.js";
import { normalizeContext } from "../paths.js";
import { installPrerequisite, missingPrerequisites } from "../prerequisites.js";
import { parseActionReference, parseCommandContext, parseLabels, parseManifestLocation, parsePrecheckTarget, requiredString } from "../request-bodies.js";
import { readResultCard } from "../result-card.js";
import { openResultPath, type ResultPaths } from "../result-paths.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute, readBody } from "./json.js";

export function actionRoutes(context: RequestHandlerContext, resultPaths: ResultPaths): PostRoutes {
    const liveCards = new LiveJobResultCards();
    return {
        "/api/datasource": jsonRoute(context, async (body) => {
            const location = parseManifestLocation(body.source);
            const payload = await runDataSource(resolveDataSource(context.manifest, location), commandContext(body, context), context.bundleRoot, context.runProcess);
            rememberDynamicActions(context, location, payload);
            return payload;
        }),
        "/api/existing-output": jsonRoute(context, async (body) => {
            const action = resolveActionReference(context.manifest, parseActionReference(body.action), context.dynamicActions);
            return findExistingOutput(context.manifest, action, commandContext(body, context), context.bundleRoot, resultPaths);
        }),
        "/api/run/stream": async (request, response) => {
            const body = await readBody(request, context);
            const resolvedAction = resolveActionReference(context.manifest, parseActionReference(body.action), context.dynamicActions);
            const { bundleRoot, manifest } = context;
            const actionContext = { ...commandContext(body, context), lastResultDocumentPaths: await lastResultDocumentPaths(bundleRoot) };
            const action = body.force === true ? await actionWithForce(resolvedAction, actionContext, bundleRoot) : resolvedAction;
            const resultSpec = resultDocumentSpecFor(manifest, action);
            await streamNDJSON(
                response,
                async (emit, signal) => {
                    const job = newJobSummary(action, actionContext, manifest);
                    liveCards.start(bundleRoot, job.id);
                    let completed = false;
                    try {
                        await runActionPreferringServer(action, actionContext, signal, bundleRoot, context.runProcess, context.jobServer, async (event: ActionEvent) => {
                            if (event.type !== "complete") return emit(event);
                            completed = true;
                            const historyCardID = await rememberJob(bundleRoot, job, signal.aborted && event.result.exitCode == null ? "unknown" : event.result, manifest, liveCards);
                            resultPaths.remember(event.result.resultDocument, bundleRoot);
                            await rememberLastResultDocument(bundleRoot, action, event.result);
                            return emit({ ...event, result: { ...event.result, historyCardID, lastResultDocumentPaths: await lastResultDocumentPaths(bundleRoot) } });
                        }, resultSpec);
                    }
                    catch (error) {
                        if (!completed) await rememberJob(bundleRoot, job, signal.aborted || error instanceof JobSubmissionUnknown ? "unknown" : "error", manifest, liveCards);
                        throw error;
                    }
                },
                (error, cause) => cause instanceof JobSubmissionUnknown
                    ? { type: "submission-unknown", jobID: cause.jobID }
                    : { type: "error", error },
            );
        },
        "/api/result/open": jsonRoute(context, async (body) => {
            await openResultPath(requiredString(body, "path"), body.reveal === true, resultPaths, context.runProcess, context.bundleRoot);
            return { ok: true };
        }),
        "/api/result/card": jsonRoute(context, async (body) => readResultCard(requiredString(body, "path"), resultPaths, context.bundleRoot)),
        "/api/jobs/result-card": jsonRoute(context, async (body) => readJobResultCard(context.bundleRoot, requiredString(body, "id"), liveCards)),
        "/api/precheck": jsonRoute(context, async (body) => {
            const target = parsePrecheckTarget(body.target);
            const labels = parseLabels(body.labels);
            if (target.kind === "setup") {
                return evaluateSetupInstallSizePrecheck(context.manifest, labels, context.bundleRoot, context.runProcess);
            }
            const action = resolveActionReference(context.manifest, target, context.dynamicActions);
            return evaluatePrecheck(action.precheck, commandContext(body, context), labels, context.bundleRoot, context.runProcess);
        }),
        "/api/prerequisites": jsonRoute(context, async (body) => {
            const action = resolveActionReference(context.manifest, parseActionReference(body.action), context.dynamicActions);
            return { missing: await missingPrerequisites(context.manifest, action, commandContext(body, context), context.bundleRoot, context.runProcess) };
        }),
        "/api/prerequisites/install/stream": async (request, response) => {
            const body = await readBody(request, context);
            const action = resolveActionReference(context.manifest, parseActionReference(body.action), context.dynamicActions);
            const id = requiredString(body, "id");
            await streamNDJSON(
                response,
                (emit, signal) => installPrerequisite(
                    context.manifest, action, id, commandContext(body, context), signal, context.bundleRoot, context.runProcess,
                    (event: ActionEvent) => {
                        if (event.type === "complete") {
                            resultPaths.remember(event.result.resultDocument, context.bundleRoot);
                        }
                        return emit(event);
                    },
                    (installAction) => resultDocumentSpecFor(context.manifest, installAction),
                ),
                (error) => ({ type: "error", error }),
            );
        },
        "/api/file-state": jsonRoute(context, async (body) => ({ values: await fileStateValues(commandContext(body, context), context.bundleRoot) })),
    };
}

function commandContext(body: LooseRecord, context: RequestHandlerContext) {
    return normalizeContext(
        {
            ...parseCommandContext(body.context),
            multiPathControls: multiPathControlsFromManifest(context.manifest),
        },
        context.bundleRoot,
    );
}

function rememberDynamicActions(context: RequestHandlerContext, location: ReturnType<typeof parseManifestLocation>, payload: unknown) {
    if (!location.controlID || location.settingID) {
        return;
    }
    const record = payload != null && typeof payload === "object" ? payload as LooseRecord : {};
    const actions = record.rowActions ?? record.actions;
    const key = locationKey(location);
    if (Array.isArray(actions)) {
        context.dynamicActions.set(key, actions);
    }
    else {
        context.dynamicActions.delete(key);
    }
}
