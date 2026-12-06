import { HttpError } from "./errors.js";
import type { JobServer } from "./job-server.js";

const defaultSubmissionWaitMs = 5_000;

interface Gate {
    activeSubmissions: number;
    pendingRestarts: number;
    restartRunning: boolean;
    restartQueue: Array<() => void>;
    submissionWaiters: Set<() => void>;
}

const gates = new WeakMap<JobServer, Gate>();

function gateFor(server: JobServer): Gate {
    let gate = gates.get(server);
    if (!gate) {
        gate = {
            activeSubmissions: 0,
            pendingRestarts: 0,
            restartRunning: false,
            restartQueue: [],
            submissionWaiters: new Set(),
        };
        gates.set(server, gate);
    }
    return gate;
}

function restartingError() {
    return new HttpError(503, "Applying folder permissions; please retry.", "job_server_restarting");
}

function wakeNextRestart(gate: Gate) {
    if (gate.activeSubmissions !== 0 || gate.restartRunning || gate.restartQueue.length === 0) return;
    gate.restartRunning = true;
    const next = gate.restartQueue.shift();
    next?.();
}

function wakeSubmissions(gate: Gate) {
    if (gate.pendingRestarts !== 0 || gate.submissionWaiters.size === 0) return;
    const waiters = [...gate.submissionWaiters];
    gate.submissionWaiters.clear();
    for (const wake of waiters) wake();
}

async function waitForRestart(gate: Gate, waitMs: number, signal?: AbortSignal): Promise<void> {
    const deadline = Date.now() + waitMs;
    while (gate.pendingRestarts > 0) {
        if (signal?.aborted) throw restartingError();
        const remaining = deadline - Date.now();
        if (remaining <= 0) throw restartingError();
        await new Promise<void>((resolve, reject) => {
            const cleanup = () => {
                clearTimeout(timer);
                gate.submissionWaiters.delete(onWake);
                signal?.removeEventListener("abort", onAbort);
            };
            const onWake = () => {
                cleanup();
                resolve();
            };
            const onAbort = () => {
                cleanup();
                reject(restartingError());
            };
            const timer = setTimeout(() => {
                cleanup();
                reject(restartingError());
            }, remaining);
            timer.unref();
            gate.submissionWaiters.add(onWake);
            signal?.addEventListener("abort", onAbort, { once: true });
        });
    }
}

/**
 * Serializes job-admission requests against exclusive job-server restarts.
 * While a restart is waiting or running, new submissions pause up to `waitMs`
 * and then fail with 503 so clients can retry cleanly.
 */
export async function withJobSubmission<T>(
    server: JobServer,
    run: () => Promise<T>,
    options?: { signal?: AbortSignal | undefined; waitMs?: number | undefined },
): Promise<T> {
    const gate = gateFor(server);
    if (gate.pendingRestarts > 0) {
        await waitForRestart(gate, options?.waitMs ?? defaultSubmissionWaitMs, options?.signal);
    }
    gate.activeSubmissions += 1;
    try {
        return await run();
    } finally {
        gate.activeSubmissions -= 1;
        wakeNextRestart(gate);
    }
}

/**
 * Runs an idle-check + restart sequence exclusively with respect to job submissions.
 * Blocks new submissions immediately, drains in-flight submissions, then runs `run`.
 */
export async function withJobServerRestart<T>(server: JobServer, run: () => Promise<T>): Promise<T> {
    const gate = gateFor(server);
    gate.pendingRestarts += 1;
    if (gate.activeSubmissions > 0 || gate.restartRunning) {
        await new Promise<void>((resolve) => {
            gate.restartQueue.push(resolve);
        });
    } else {
        gate.restartRunning = true;
    }
    try {
        return await run();
    } finally {
        gate.restartRunning = false;
        gate.pendingRestarts -= 1;
        if (gate.restartQueue.length > 0) {
            wakeNextRestart(gate);
        } else {
            wakeSubmissions(gate);
        }
    }
}
