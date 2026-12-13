import type { LooseRecord } from "../../../../shared/types.js";
import { multiPathControlsFromManifest } from "../../../../shared/rendering.js";
import { resultDocumentSpecFor } from "../../../../shared/result-document.js";
import { evaluatePrecheck, evaluateSetupInstallSizePrecheck, fileStateValues, runDataSource, type ActionEvent } from "../action-runner.js";
import { actionWithForce, findExistingOutput } from "../existing-output.js";
import { errorMessage, HttpError } from "../errors.js";
import { JobCancelled, JobStatusUnknown, runActionPreferringServer } from "../job-server-action.js";
import { LiveJobResultCards, newJobSummary, readJobResultCard, rememberJob } from "../job-history.js";
import { lastResultDocumentPaths, rememberLastResultDocument } from "../last-result-documents.js";
import { locationKey, resolveActionReference, resolveDataSource } from "../manifest-lookup.js";
import { streamNDJSON } from "../ndjson.js";
import { normalizeContext } from "../paths.js";
import { installPrerequisite, missingPrerequisites } from "../prerequisites.js";
import { optionalString, parseActionReference, parseCommandContext, parseLabels, parseManifestLocation, parsePrecheckTarget, requiredString } from "../request-bodies.js";
import { readResultCard } from "../result-card.js";
import { openResultPath, type ResultPaths } from "../result-paths.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { assertCurrentBundleGeneration, jsonRoute, readBody } from "./json.js";

export function actionRoutes(context: RequestHandlerContext, resultPaths: ResultPaths): PostRoutes {
    type ActiveRun = { stop?: () => void | Promise<void>; detached?: boolean };
    const activeRuns = new Map<string, ActiveRun>();
    const liveCards = new LiveJobResultCards();
    return {
        "/api/datasource": jsonRoute(context, async (body) => {
            const location = parseManifestLocation(body.source);
            const { bundleRoot, dynamicActions, manifest } = context;
            const bundleGeneration = context.bundleGeneration ?? 0;
            const payload = await runDataSource(
                resolveDataSource(manifest, location),
                commandContext(body, context),
                bundleRoot,
                context.runProcess,
                context.isOnlineOnlyPath,
            );
            if (
                !context.setupContextChanging &&
                context.dynamicActions === dynamicActions &&
                context.bundleRoot === bundleRoot &&
                (context.bundleGeneration ?? 0) === bundleGeneration
            ) {
                rememberDynamicActions(context, location, payload);
            }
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
            assertCurrentBundleGeneration(context, request);
            if (context.bundleRoot !== bundleRoot) {
                throw new HttpError(412, "bundleStateStale", "stale_bundle_generation");
            }
            const resultSpec = resultDocumentSpecFor(manifest, action);
            const runID = optionalString(body, "runID");
            if (runID && activeRuns.has(runID)) throw new HttpError(409, "Run ID is already in use.");
            const stop = new AbortController();
            const active: ActiveRun = {};
            if (runID) activeRuns.set(runID, active);
            try {
                await streamNDJSON(
                    response,
                    async (emit, disconnect) => {
                        // Only an explicit UI switch detaches the run without cancelling it.
                        const interrupted = new AbortController();
                        disconnect.addEventListener("abort", () => {
                            if (!active.detached) interrupted.abort();
                        }, { once: true });
                        const signal = AbortSignal.any([interrupted.signal, stop.signal]);
                        // A quiet action (a small edit) keeps no Run history entry.
                        const job = action.quiet === true ? null : newJobSummary(action, actionContext, manifest);
                        if (job) liveCards.start(bundleRoot, job.id);
                        let completed = false;
                        try {
                            await runActionPreferringServer(action, actionContext, signal, bundleRoot, context.runProcess, context.jobServer, async (event: ActionEvent) => {
                                if (runID && event.type === "start") {
                                    active.stop ??= () => stop.abort();
                                    await emit(job ? { ...event, historyJobID: job.id } : event);
                                    return emit({ type: "stop-available" });
                                }
                                // The run's saved Run history entry, so deleting the job from the Jobs list removes both.
                                if (event.type === "start") return emit(job ? { ...event, historyJobID: job.id } : event);
                                if (event.type !== "complete") return emit(event);
                                completed = true;
                                const historyCardID = job
                                    ? await rememberJob(bundleRoot, job, signal.aborted && event.result.exitCode == null ? "unknown" : event.result, manifest, liveCards)
                                    : undefined;
                                resultPaths.remember(event.result.resultDocument, bundleRoot);
                                await rememberLastResultDocument(bundleRoot, action, event.result);
                                return emit({ ...event, result: { ...event.result, historyCardID, lastResultDocumentPaths: await lastResultDocumentPaths(bundleRoot) } });
                            }, resultSpec, (stopJob) => { active.stop = stopJob; }, context.isOnlineOnlyPath);
                        }
                        catch (error) {
                            if (!completed) {
                                const failure = actionFailureEvent(errorMessage(error), error, stop.signal.aborted);
                                const outcome = failure.type === "cancelled" ? "cancelled"
                                    : disconnect.aborted || failure.type === "status-unknown" ? "unknown" : "error";
                                if (job) await rememberJob(bundleRoot, job, outcome, manifest, liveCards);
                            }
                            throw error;
                        }
                    },
                    (error, cause) => actionFailureEvent(error, cause, stop.signal.aborted),
                );
            }
            finally {
                if (runID) activeRuns.delete(runID);
            }
        },
        "/api/run/stop": jsonRoute(context, async (body) => {
            await activeRuns.get(requiredString(body, "runID"))?.stop?.();
            return { ok: true };
        }),
        "/api/run/detach": jsonRoute(context, async ({ runIDs }) => {
            if (!Array.isArray(runIDs) || runIDs.some((id) => typeof id !== "string" || !id)) {
                throw new HttpError(400, "Expected run IDs.");
            }
            for (const id of runIDs) {
                const active = activeRuns.get(id);
                if (active) active.detached = true;
            }
            return { ok: true };
        }),
        "/api/result/open": jsonRoute(context, async (body) => {
            await openResultPath(requiredString(body, "path"), body.reveal === true, resultPaths, context.bundleRoot, context.launchExternalProcess);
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
        "/api/file-state": jsonRoute(context, async (body) => ({
            values: await fileStateValues(commandContext(body, context), context.bundleRoot, context.isOnlineOnlyPath),
        })),
    };
}

function actionFailureEvent(error: string, cause: unknown, stopped: boolean): LooseRecord {
    if (cause instanceof JobStatusUnknown) return { type: "status-unknown", jobID: cause.jobID };
    if (cause instanceof JobCancelled || (stopped && error === "Process cancelled.")) return { type: "cancelled" };
    return { type: "error", error };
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
