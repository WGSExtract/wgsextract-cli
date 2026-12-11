import { HttpError } from "./errors.js";
import type { JobServerAddress } from "./job-server-client.js";
import type { JobServer } from "./job-server.js";

const defaultSubmissionWaitMs = 5_000;
const defaultResultDrainWaitMs = 2_000;

interface Gate {
    activeSubmissions: number;
    pendingRestarts: number;
    restartRunning: boolean;
    restartQueue: Array<() => void>;
    submissionWaiters: Set<() => void>;
    resultReaders: Map<JobServerAddress, number>;
    resultDrainWaiters: Map<JobServerAddress, Set<() => void>>;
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
            resultReaders: new Map(),
            resultDrainWaiters: new Map(),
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

function waitForNextWake(gate: Gate, remaining: number, signal?: AbortSignal): Promise<void> {
    return new Promise<void>((resolve, reject) => {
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
        const deadline = Date.now() + (options?.waitMs ?? defaultSubmissionWaitMs);
        while (gate.pendingRestarts > 0) {
            if (options?.signal?.aborted) throw restartingError();
            const remaining = deadline - Date.now();
            if (remaining <= 0) throw restartingError();
            await waitForNextWake(gate, remaining, options?.signal);
        }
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
 * Acquires a reader lease for a caller that will follow and read final results
 * from a specific `JobServerAddress`. Acquire inside `withJobSubmission` once a
 * job is accepted so there is no gap between admission and result reads.
 */
export function acquireJobResultLease(server: JobServer, address: JobServerAddress): () => void {
    const gate = gateFor(server);
    gate.resultReaders.set(address, (gate.resultReaders.get(address) ?? 0) + 1);
    let released = false;
    return () => {
        if (released) return;
        released = true;
        const remaining = (gate.resultReaders.get(address) ?? 0) - 1;
        if (remaining > 0) {
            gate.resultReaders.set(address, remaining);
            return;
        }
        gate.resultReaders.delete(address);
        const waiters = gate.resultDrainWaiters.get(address);
        if (!waiters) return;
        gate.resultDrainWaiters.delete(address);
        for (const wake of waiters) wake();
    };
}

/**
 * Waits up to `waitMs` for in-flight result readers on `address` to finish
 * (called after confirming no jobs remain active). Returns true when all readers
 * have released, or false if readers are still active when the wait expires.
 */
export async function waitForJobResultReaders(
    server: JobServer,
    address: JobServerAddress,
    waitMs = defaultResultDrainWaitMs,
): Promise<boolean> {
    const gate = gates.get(server);
    if (!gate || (gate.resultReaders.get(address) ?? 0) === 0) return true;
    const deadline = Date.now() + waitMs;
    while ((gate.resultReaders.get(address) ?? 0) > 0) {
        const remaining = deadline - Date.now();
        if (remaining <= 0) return false;
        await new Promise<void>((resolve) => {
            let waiters = gate.resultDrainWaiters.get(address);
            if (!waiters) {
                waiters = new Set();
                gate.resultDrainWaiters.set(address, waiters);
            }
            const cleanup = () => {
                clearTimeout(timer);
                const current = gate.resultDrainWaiters.get(address);
                current?.delete(onWake);
                if (current && current.size === 0) gate.resultDrainWaiters.delete(address);
            };
            const onWake = () => {
                cleanup();
                resolve();
            };
            const timer = setTimeout(onWake, remaining);
            timer.unref();
            waiters.add(onWake);
        });
    }
    return true;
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
