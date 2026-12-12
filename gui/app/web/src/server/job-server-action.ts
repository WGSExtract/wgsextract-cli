import { randomUUID } from "node:crypto";
import { interpolate } from "../../../shared/rendering.js";
import { parseResultDocument, type ResultDocumentSpec } from "../../../shared/result-document.js";
import type { ActionSpec, CommandContext, LooseRecord, RunProcess, ServerOperationSpec } from "../../../shared/types.js";
import { contextWithFileState, runAction, type ActionEmit, type ActionRunResult } from "./action-runner.js";
import type { CloudOfflineChecker } from "./cloud-offline.js";
import { errorMessage } from "./errors.js";
import { acquireJobResultLease, withJobSubmission } from "./job-admission-gate.js";
import { cancelJob, followJob, getJob, jobLog, startJob, type JobEvent, type JobServerAddress } from "./job-server-client.js";
import type { JobServer } from "./job-server.js";
import { TailBuffer } from "./tail-buffer.js";

/** How long a cancelled job may take to finish before the run stops waiting for it. */
const cancelWaitMs = 60_000;
const jobRequestTimeoutMs = 15_000;

/** The result keeps the end of a job's output, as it does for a command; all of it is still streamed. */
const maxOutputBytes = 1_048_576;

export class JobStatusUnknown extends Error {
    constructor(readonly jobID: string | null) {
        super(jobID ? `Job status could not be confirmed: ${jobID}` : "Job status could not be confirmed");
    }
}

export class JobCancelled extends Error {
    constructor() {
        super("Process cancelled.");
    }
}

/**
 * Runs an action with a `serverOperation` as a job on the bundle's job server, and every
 * other action (or any action when the server can't be started or refuses the job) as
 * its command. With `resultSpec`, the result document comes from the job record's `result`
 * or from the command's stdout.
 */
export async function runActionPreferringServer(
    action: ActionSpec,
    context: CommandContext,
    signal: AbortSignal | undefined,
    bundleRoot: string,
    runProcess: RunProcess,
    jobServer: JobServer | undefined,
    emit: ActionEmit = () => { },
    resultSpec?: ResultDocumentSpec,
    registerStop?: (stop: () => Promise<void>) => void,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<ActionRunResult> {
    const operation = action.serverOperation;
    if (operation && jobServer && !signal?.aborted) {
        const parameters = renderedParameters(operation, await contextWithFileState(context, bundleRoot, checkOnlineOnly));
        const job = await startServerJob(jobServer, operation.operation, parameters, action.resultCard === true, emit, signal);
        if (job) {
            try {
                return await runJob(job.address, job.id, `${operation.operation} ${JSON.stringify(parameters)}`, signal, emit, resultSpec, registerStop);
            } finally {
                job.releaseReader();
            }
        }
    }
    return runAction(action, context, signal, bundleRoot, runProcess, emit, resultSpec, undefined, checkOnlineOnly);
}

/** Returns no job only when the server could not have accepted the submission. */
async function startServerJob(jobServer: JobServer, operation: string, parameters: LooseRecord, card: boolean, emit: ActionEmit, signal?: AbortSignal): Promise<{ address: JobServerAddress; id: string; releaseReader: () => void } | undefined> {
    const id = randomUUID();
    for (let attempt = 0; attempt < 2; attempt += 1) {
        const submission = await withJobSubmission(jobServer, async () => {
            const address = await jobServer.address();
            if (!address || signal?.aborted) return undefined;
            const jobID = address.clientJobIDs ? id : null;
            await emit({ type: "submission-pending", jobID });
            const network = await jobServer.networkMode?.();
            if (signal?.aborted) return undefined;
            const started = await startJob(address, jobID, operation, network ? { ...parameters, network } : parameters, card);
            const releaseReader = started.kind === "accepted" ? acquireJobResultLease(jobServer, address) : undefined;
            return { address, jobID, started, releaseReader };
        }, { signal });
        if (!submission) return undefined;
        const { address, jobID, started, releaseReader } = submission;
        if (started.kind === "accepted") return { address, id: started.job.id, releaseReader: releaseReader ?? (() => {}) };
        if (started.kind === "blocked") throw new Error(started.reason);
        if (started.kind === "indeterminate") {
            console.warn(`Could not confirm submission for '${operation}': ${started.reason}`);
            throw new JobStatusUnknown(jobID);
        }
        console.warn(`Job server did not accept '${operation}': ${started.reason}`);
        if (started.kind === "rejected") return undefined;
        await jobServer.stop(address).catch(() => undefined);
    }
    return undefined;
}

/** String values are interpolated, and left out when that leaves them empty; other values are sent as written. */
export function renderedParameters(operation: ServerOperationSpec, context: CommandContext): LooseRecord {
    const parameters: LooseRecord = {};
    for (const [key, value] of Object.entries(operation.parameters ?? {})) {
        if (typeof value !== "string") {
            parameters[key] = value;
            continue;
        }
        const rendered = interpolate(value, context).trim();
        if (rendered) {
            parameters[key] = rendered;
        }
    }
    return parameters;
}

async function runJob(
    address: JobServerAddress,
    id: string,
    command: string,
    signal: AbortSignal | undefined,
    emit: ActionEmit,
    resultSpec: ResultDocumentSpec | undefined,
    registerStop: ((stop: () => Promise<void>) => void) | undefined,
): Promise<ActionRunResult> {
    const startedAt = new Date().toISOString();
    const stdout = new TailBuffer(maxOutputBytes);
    const write = (text: string) => {
        stdout.push(Buffer.from(text));
        void emit({ type: "output", stream: "stdout", text });
    };
    const stopFollowing = new AbortController();
    let stopRequested = false;
    let following = true;
    let cancelTimer: NodeJS.Timeout | undefined;
    const requestStop = async () => {
        await cancelJob(address, id, AbortSignal.timeout(jobRequestTimeoutMs));
        if (following) cancelTimer ??= setTimeout(() => stopFollowing.abort(), cancelWaitMs);
    };
    registerStop?.(requestStop);
    const onAbort = () => {
        stopRequested = true;
        requestStop().catch((error: unknown) => {
            console.warn(`Could not cancel job ${id}: ${errorMessage(error)}`);
            stopFollowing.abort();
        });
    };
    if (signal?.aborted) {
        onAbort();
    }
    else {
        signal?.addEventListener("abort", onAbort, { once: true });
    }
    try {
        if (!stopRequested) await emit({ type: "start", command, startedAt, jobID: id });
        await followJob(address, id, (event) => {
            const line = eventLine(event);
            if (line) {
                write(`${line}\n`);
            }
        }, stopFollowing.signal).catch(() => undefined);
    }
    finally {
        following = false;
        signal?.removeEventListener("abort", onAbort);
        clearTimeout(cancelTimer);
    }
    // A disconnected events stream or a stop request doesn't tell us how the job ended.
    const job = await getJob(address, id, AbortSignal.timeout(jobRequestTimeoutMs)).catch(() => {
        throw new JobStatusUnknown(id);
    });
    if (job.status === "cancelled") throw new JobCancelled();
    if (!["succeeded", "failed", "interrupted"].includes(job.status)) throw new JobStatusUnknown(id);
    // The log is useful, but a failed download cannot change the confirmed result.
    const log = await jobLog(address, id, AbortSignal.timeout(jobRequestTimeoutMs)).catch((error: unknown) => {
        console.warn(`Could not read log for job ${id}: ${errorMessage(error)}`);
        return "";
    });
    if (log) {
        write(log.endsWith("\n") ? log : `${log}\n`);
    }
    const stderr = job.error == null ? "" : `${errorText(job.error)}\n`;
    if (stderr) {
        void emit({ type: "output", stream: "stderr", text: stderr });
    }
    const result: ActionRunResult = {
        exitCode: typeof job.exit_code === "number" ? job.exit_code : job.status === "succeeded" ? 0 : 1,
        signal: null,
        stdout: stdout.text(),
        stderr,
        stdoutTruncated: stdout.truncated,
        startedAt,
        finishedAt: new Date().toISOString(),
        command,
        ...(resultSpec ? { resultDocument: jobResultDocument(job.result, resultSpec) } : {}),
    };
    await emit({ type: "complete", result });
    return result;
}

function eventLine(event: JobEvent): string | undefined {
    const { data } = event;
    if (event.type === "status" && typeof data.status === "string") {
        return `[job] ${data.status}`;
    }
    if (event.type === "progress") {
        const fraction = typeof data.fraction === "number" ? ` (${Math.round(data.fraction * 100)}%)` : "";
        const label = [data.stage, data.message].filter((part) => typeof part === "string" && part).join(": ");
        return label || fraction ? `[progress] ${label}${fraction}` : undefined;
    }
    return undefined;
}

function errorText(error: unknown): string {
    if (error && typeof error === "object" && "message" in error) {
        return String(error.message);
    }
    return typeof error === "string" ? error : JSON.stringify(error);
}

/** A job record's `result` is the declared document, but `wgsextract serve` leaves out its `schema` to keep records short. */
function jobResultDocument(value: unknown, spec: ResultDocumentSpec) {
    return parseResultDocument(value != null && typeof value === "object" ? { schema: spec.format, ...value } : value, spec.format);
}
