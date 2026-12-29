import { applyDataSourcePayload, checkedOptionsForContext, hydrateRows, splitPathList } from "../../../shared/rendering.js";
import { api, ApiResponseError } from "./api.js";
import { controlWithID, errorMessage } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import type { ActionReference, ActionSpec, ActionStatus, ActionStatusResponse, CommandContext, DataSourceError, DataSourcePayload, FileStateResponse, ManifestLocation, PrecheckResult, StorageSummaryResponse } from "../../../shared/types.js";

const precheckLabelKeys = [
    "actionPrecheckDiskSpaceTitle",
    "actionPrecheckDiskSpaceInfoTitle",
    "actionPrecheckDiskSpaceMessageFormat",
    "actionPrecheckDiskSpaceInfoFormat",
];

/** The localized strings a precheck message is built from. */
export function precheckLabels() {
    return Object.fromEntries(precheckLabelKeys.flatMap((key) => {
        const value = state.labels[key];
        return typeof value === "string" ? [[key, value]] : [];
    }));
}

let dataSourceGeneration = 0;
/** Bumped when one data source is dropped, so a load already under way for it can't refill the cache. */
const keyGenerations = new Map<string, number>();
const sourcePages = new Map<string, string>();

let storageSummaryGeneration = 0;
let failedStorageSummaryKey = "";

export function clearStorageSummaryCache() {
    storageSummaryGeneration += 1;
    failedStorageSummaryKey = "";
    state.storageSummary = null;
    state.storageSummaryKey = "";
    state.loadingStorageSummary = false;
}

/** Calculates storage use again on the user's request, and from then on whenever it goes stale. */
export function requestStorageSummary() {
    if (!isBundleTokenCurrent(captureBundleToken())) return;
    state.storageSummaryRequested = true;
    clearStorageSummaryCache();
    scheduleRender();
}

export function ensureStorageSummary(key: string, onSettled?: () => void) {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
    if (state.storageSummaryKey === key && (state.storageSummary || state.loadingStorageSummary || failedStorageSummaryKey === key)) {
        return;
    }
    if (state.setupRun?.status === "running" || state.workspaceMove?.running === true) {
        return;
    }
    if (state.storageSummaryKey !== key) {
        state.storageSummary = null;
        failedStorageSummaryKey = "";
    }
    state.storageSummaryKey = key;
    state.loadingStorageSummary = true;
    storageSummaryGeneration += 1;
    const generation = storageSummaryGeneration;
    const current = () => isBundleTokenCurrent(bundle) && generation === storageSummaryGeneration && state.storageSummaryKey === key;
    api<StorageSummaryResponse>("/api/storage/summary", { method: "POST", bundleGeneration: bundle.bundleGeneration, body: {} })
        .then((summary) => {
            if (current()) {
                state.storageSummary = summary;
                failedStorageSummaryKey = "";
            }
        })
        .catch(() => {
            if (current()) {
                failedStorageSummaryKey = key;
            }
        })
        .finally(() => {
            if (current()) {
                state.loadingStorageSummary = false;
                onSettled?.();
            }
        });
}

export function clearDataSourceCache() {
    dataSourceGeneration += 1;
    keyGenerations.clear();
    sourcePages.clear();
    state.dataSourcePayloads.clear();
    state.staleDataSourcePayloads.clear();
    state.dataSourceErrors.clear();
    state.loadingDataSources.clear();
    clearStorageSummaryCache();
    clearActionStatusCache();
}

/** Drops cached results, errors and loads so the selected sources load again. Read-only previews can retain their last result. */
export function invalidateDataSources(drop: (key: string) => boolean, retain?: (key: string) => boolean) {
    const keys = new Set([...state.dataSourcePayloads.keys(), ...state.staleDataSourcePayloads.keys(), ...state.dataSourceErrors.keys(), ...state.loadingDataSources]);
    for (const key of keys) {
        if (drop(key)) {
            invalidateDataSource(key, retain?.(key));
        }
    }
}

function invalidateDataSource(key: string, retain = false) {
    keyGenerations.set(key, (keyGenerations.get(key) ?? 0) + 1);
    if (retain) {
        const payload = state.dataSourcePayloads.get(key);
        if (payload?.rows?.length) state.staleDataSourcePayloads.set(key, payload);
    } else {
        state.staleDataSourcePayloads.delete(key);
        sourcePages.delete(key);
    }
    state.dataSourcePayloads.delete(key);
    state.dataSourceErrors.delete(key);
    state.loadingDataSources.delete(key);
}

/** Drops a data source's cached result, failure or load when another page started it. */
export function dropDataSourceOfOtherPage(key: string, source: ManifestLocation) {
    // Two pages can reuse a field ID without sharing its data source or its failure.
    const previousPage = sourcePages.get(key);
    if (previousPage !== undefined && previousPage !== source.pageID) {
        invalidateDataSource(key);
    }
}

export function ensureDataSource(key: string, source: ManifestLocation, context: CommandContext) {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
    dropDataSourceOfOtherPage(key, source);
    if (state.dataSourcePayloads.has(key) || state.dataSourceErrors.has(key) || state.loadingDataSources.has(key)) {
        return;
    }
    // Data sources may need what setup installs; runSetup clears them when it ends, which loads them again.
    if (state.setupRun?.status === "running") {
        return;
    }
    sourcePages.set(key, source.pageID);
    state.loadingDataSources.add(key);
    const generation = dataSourceGeneration;
    const keyGeneration = keyGenerations.get(key) ?? 0;
    const current = () => isBundleTokenCurrent(bundle) && generation === dataSourceGeneration && keyGeneration === (keyGenerations.get(key) ?? 0);
    api<DataSourcePayload>("/api/datasource", { method: "POST", bundleGeneration: bundle.bundleGeneration, body: { source, context } })
        .then((payload) => {
        if (!current()
            || Object.keys(payload.displayPaths ?? {}).some((id) => state.fieldValues[id] !== context.fieldValues?.[id])) {
            return;
        }
        state.dataSourcePayloads.set(key, payload);
        selectDefaultDataSourceOption(key, payload);
        keepListedSelection(key, payload);
        state.dataSourceErrors.delete(key);
    })
        .catch((error) => {
        if (current()) {
            const diag = dataSourceError(error);
            if (
                state.fieldValues.mygenomes_entry
                && /No My Genomes entry\b/i.test(diag.details)
            ) {
                delete state.fieldValues.mygenomes_entry;
                delete state.fieldValues.mygenomes_entry_name;
                state.dataSourceErrors.delete(key);
                state.dataSourcePayloads.delete(key);
                return;
            }
            state.dataSourceErrors.set(key, diag);
        }
    })
        .finally(() => {
        if (current()) {
            state.staleDataSourcePayloads.delete(key);
            state.loadingDataSources.delete(key);
            scheduleRender();
        }
    });
}

function dataSourceError(error: unknown): DataSourceError {
    const body = error instanceof ApiResponseError ? error.body : undefined;
    if (body && typeof body === "object" && "dataSourceError" in body) {
        const diagnostic = body.dataSourceError;
        if (diagnostic && typeof diagnostic === "object" && "code" in diagnostic && "details" in diagnostic
            && (diagnostic.code === "setup-required" || diagnostic.code === "command-unavailable" || diagnostic.code === "load-failed")
            && typeof diagnostic.details === "string") {
            return { code: diagnostic.code, details: diagnostic.details };
        }
    }
    return { code: "load-failed", details: errorMessage(error) };
}
const pendingPrechecks = new Map<string, AbortController>();
let visiblePrechecks: Set<string> | undefined;

export function beginActionPrecheckRender() {
    visiblePrechecks = new Set();
}

export function endActionPrecheckRender() {
    const visible = visiblePrechecks;
    visiblePrechecks = undefined;
    if (visible) dropActionPrechecks((key) => !visible.has(key));
}

export function clearActionPrecheckCache() {
    dropActionPrechecks(() => true);
}

function dropActionPrechecks(drop: (key: string) => boolean) {
    for (const [key, request] of pendingPrechecks) {
        if (!drop(key)) continue;
        request.abort();
        pendingPrechecks.delete(key);
        state.loadingActionPrechecks.delete(key);
    }
    for (const cache of [state.actionPrechecks, state.actionPrecheckErrors]) {
        for (const key of cache.keys()) {
            if (drop(key)) cache.delete(key);
        }
    }
}

export function ensureActionPrecheck(key: string, reference: ActionReference, context: CommandContext) {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return null;
    }
    if (key) visiblePrechecks?.add(key);
    if (!key || state.actionPrechecks.has(key) || state.actionPrecheckErrors.has(key) || state.loadingActionPrechecks.has(key)) {
        return state.actionPrechecks.get(key) ?? null;
    }
    const request = new AbortController();
    pendingPrechecks.set(key, request);
    state.loadingActionPrechecks.add(key);
    api<PrecheckResult>("/api/precheck", {
        method: "POST",
        bundleGeneration: bundle.bundleGeneration,
        body: { target: { kind: "action", ...reference }, context, labels: precheckLabels() },
        signal: request.signal,
    })
        .then((result) => {
        if (!request.signal.aborted && isBundleTokenCurrent(bundle)) state.actionPrechecks.set(key, result);
    })
        .catch((error) => {
        if (!request.signal.aborted && isBundleTokenCurrent(bundle)) state.actionPrecheckErrors.set(key, errorMessage(error));
    })
        .finally(() => {
        if (pendingPrechecks.get(key) === request) {
            pendingPrechecks.delete(key);
        }
        if (request.signal.aborted || !isBundleTokenCurrent(bundle)) return;
        state.loadingActionPrechecks.delete(key);
        scheduleRender();
    });
    return null;
}
export function retryDataSource(key: string) {
    if (!isBundleTokenCurrent(captureBundleToken())) return;
    state.dataSourceErrors.delete(key);
    scheduleRender();
}
export function retryActionPrecheck(key: string) {
    if (!isBundleTokenCurrent(captureBundleToken())) return;
    state.actionPrecheckErrors.delete(key);
    scheduleRender();
}
let fileStateGeneration = 0;

export function clearFileStateCache() {
    fileStateGeneration += 1;
    state.fileStateValues.clear();
    state.loadingFileStates.clear();
    clearActionStatusCache();
}

let actionStatusGeneration = 0;
interface PendingActionStatusBatch {
    context: CommandContext;
    refs: Map<string, ActionReference>;
}
let pendingActionStatusBatches: Map<string, PendingActionStatusBatch> | undefined;

export function clearActionStatusCache() {
    actionStatusGeneration += 1;
    state.actionStatuses.clear();
    state.loadingActionStatuses.clear();
}

export function beginActionStatusRender() {
    pendingActionStatusBatches = new Map();
}

export function actionStatusRefKey(reference: ActionReference): string {
    if (reference.controlID) {
        return `${reference.pageID}/${reference.sectionID}/${reference.controlID}/${reference.actionID}`;
    }
    return `${reference.pageID}/${reference.sectionID}/${reference.actionID}`;
}

function actionStatusContextKey(context: CommandContext): string {
    return JSON.stringify({
        fieldValues: context.fieldValues,
        checkedOptions: checkedOptionsForContext(context.checkedOptions ?? {}),
        configValues: context.configValues,
        rowValues: context.rowValues,
        bundleRootPath: context.bundleRootPath,
    });
}

export function lookupActionStatus(reference: ActionReference, context: CommandContext): ActionStatus | undefined {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle) || !reference.pageID || !reference.sectionID || !reference.actionID) {
        return undefined;
    }
    const ctxKey = actionStatusContextKey(context);
    const refKey = actionStatusRefKey(reference);
    const cacheKey = `${ctxKey}::${refKey}`;
    const cached = state.actionStatuses.get(cacheKey);
    if (cached !== undefined) {
        return cached;
    }
    if (!state.loadingActionStatuses.has(cacheKey) && pendingActionStatusBatches) {
        let batch = pendingActionStatusBatches.get(ctxKey);
        if (!batch) {
            batch = { context, refs: new Map() };
            pendingActionStatusBatches.set(ctxKey, batch);
        }
        batch.refs.set(refKey, reference);
    }
    return undefined;
}

export function endActionStatusRender() {
    const batches = pendingActionStatusBatches;
    pendingActionStatusBatches = undefined;
    if (!batches || batches.size === 0) {
        return;
    }
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
    const generation = actionStatusGeneration;
    const current = () => isBundleTokenCurrent(bundle) && generation === actionStatusGeneration;
    for (const [ctxKey, batch] of batches) {
        const refs = [...batch.refs.values()];
        if (refs.length === 0) continue;
        const keys = refs.map((ref) => `${ctxKey}::${actionStatusRefKey(ref)}`);
        for (const k of keys) {
            state.loadingActionStatuses.add(k);
        }
        api<ActionStatusResponse>("/api/action-status", {
            method: "POST",
            bundleGeneration: bundle.bundleGeneration,
            body: { actions: refs, context: batch.context },
        })
            .then((response) => {
                if (!current()) return;
                const statuses = response.statuses ?? {};
                for (const ref of refs) {
                    const rk = actionStatusRefKey(ref);
                    state.actionStatuses.set(`${ctxKey}::${rk}`, statuses[rk] ?? { alreadyRun: false });
                }
            })
            .catch(() => {
                if (!current()) return;
                for (const k of keys) {
                    state.actionStatuses.set(k, { alreadyRun: false });
                }
            })
            .finally(() => {
                if (!current()) return;
                for (const k of keys) {
                    state.loadingActionStatuses.delete(k);
                }
                scheduleRender();
            });
    }
}

export function contextWithFileState(context: CommandContext): CommandContext {
    const key = fileStateKey(context);
    ensureFileState(key, context);
    const fileStateValues = state.fileStateValues.get(key);
    return fileStateValues ? { ...context, fileStateValues } : context;
}

/** The file-state properties `/api/file-state` reports for each path value, read as `{{bam_path.isIndexed}}`. */
const fileStateProperties = ["pathExtension", "isIndexed", "isSorted", "isUnaligned", "isGvcf", "isBgzf", "isOnlineOnly", "exists", "fileSize", "fileSizeGB", "parentDir", "microarrayMissingY", "microarrayMissingMt"];
const fileStatePlaceholder = new RegExp(`\\.(?:${fileStateProperties.join("|")})\\b`);

/** Whether any of the action's conditions, command, precheck or text reads a file-state value. */
function actionReadsFileState(action: ActionSpec): boolean {
    return fileStatePlaceholder.test(JSON.stringify(action));
}

/**
 * The context these actions are judged and run with: file state is requested only when one of them reads it, so a
 * table's rows (each its own request) don't ask the daemon to inspect files no action looks at.
 */
export function contextWithFileStateFor(actions: readonly ActionSpec[], context: CommandContext): CommandContext {
    return actions.some(actionReadsFileState) ? contextWithFileState(context) : context;
}
function ensureFileState(key: string, context: CommandContext) {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle) || !key || state.fileStateValues.has(key) || state.loadingFileStates.has(key)) {
        return;
    }
    const generation = fileStateGeneration;
    const current = () => isBundleTokenCurrent(bundle) && generation === fileStateGeneration;
    state.loadingFileStates.add(key);
    api<FileStateResponse>("/api/file-state", { method: "POST", bundleGeneration: bundle.bundleGeneration, body: { context } })
        .then((result) => {
        if (!current()) {
            return;
        }
        state.fileStateValues.set(key, result.values ?? {});
    })
        .catch((error) => {
        if (!current()) {
            return;
        }
        console.warn(`Could not resolve file state: ${errorMessage(error)}`);
        state.fileStateValues.set(key, {});
    })
        .finally(() => {
        if (!current()) {
            return;
        }
        state.loadingFileStates.delete(key);
        scheduleRender();
    });
}
function fileStateKey(context: CommandContext) {
    return JSON.stringify({
        fieldValues: context.fieldValues,
        configValues: context.configValues,
        rowValues: context.rowValues,
        bundleRootPath: context.bundleRootPath,
    });
}
export function actionPrecheckKey(action: ActionSpec, context: CommandContext, reference: ActionReference) {
    return JSON.stringify({
        reference,
        precheck: action.precheck,
        fieldValues: context.fieldValues,
        checkedOptions: checkedOptionsForContext(context.checkedOptions ?? {}),
        configValues: context.configValues,
        rowValues: context.rowValues,
        bundleRootPath: context.bundleRootPath,
    });
}
/** A selectable list's checked rows that are no longer listed (removed, or another entry's) are unchecked. */
export function keepListedSelection(key: string, payload: DataSourcePayload) {
    const control = key.startsWith("control:") ? controlWithID(key.slice("control:".length)) : undefined;
    const selectable = control?.selectable;
    if (!control || !selectable) {
        return;
    }
    const values = hydrateRows(applyDataSourcePayload(control, payload)).map((row) => String(row.values?.[selectable.value] ?? ""));
    // A removed row stays removed while the data source returns it, and leaves the removed list once it doesn't.
    const removedField = selectable.removedField;
    const removed = removedField ? splitPathList(state.fieldValues[removedField]) : [];
    const keptRemoved = removed.filter((value) => values.includes(value));
    if (removedField && keptRemoved.length !== removed.length) {
        state.fieldValues[removedField] = keptRemoved.join("\n");
    }
    const listed = new Set(values.filter((value) => !keptRemoved.includes(value)));
    const checked = splitPathList(state.fieldValues[selectable.field]);
    const kept = checked.filter((value) => listed.has(value));
    if (kept.length !== checked.length) {
        state.fieldValues[selectable.field] = kept.join("\n");
    }
}

export function selectDefaultDataSourceOption(key: string, payload: DataSourcePayload) {
    const options = payload.options;
    if (!options?.length) {
        return;
    }
    const defaultValue = (options.find((option) => option.selected) ?? options[0])?.id ?? "";
    if (key.startsWith("control:")) {
        const controlID = key.slice("control:".length);
        const current = String(state.fieldValues[controlID] ?? "").trim();
        if (!current || !options.some((option) => option.id === current)) {
            state.fieldValues[controlID] = defaultValue;
            state.autoFilledFieldIDs.add(controlID);
        }
        return;
    }
    if (key.startsWith("setting:")) {
        const configKey = key.slice("setting:".length);
        const current = String(state.configValues[configKey] ?? "").trim();
        if (!current || !options.some((option) => option.id === current)) {
            state.configValues[configKey] = defaultValue;
        }
    }
}
