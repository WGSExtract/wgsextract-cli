import { homedir } from "node:os";
import { renderedCommand } from "../../../shared/rendering.js";
import type { JobServerSpec, RunProcess } from "../../../shared/types.js";
import { errorMessage } from "./errors.js";
import type { JobServerAddress } from "./job-server-client.js";
import { bundleEnvironment } from "./paths.js";
import { isPlatformScriptReference, resolvePlatformScriptPath } from "./platform-scripts.js";
import { localJobServerURL } from "./local-job-server-url.js";
import type { NetworkMode } from "../../../shared/network-settings.js";
import { cliNetworkArguments, isLegacyBundledCli, isWgsExtractCli } from "./cli-network-policy.js";

const defaultStartupTimeoutSeconds = 60;
const defaultStopTimeoutMs = 5_000;

export interface JobServerOptions {
    /** How long `stop()` waits for the running process to exit before rejecting. */
    stopTimeoutMs?: number;
}

export interface JobServer {
    /** The running server's address, starting it on first use; undefined when it can't be started. */
    address: () => Promise<JobServerAddress | undefined>;
    /** A passive read: never starts a CLI process. */
    activeAddress: () => JobServerAddress | undefined;
    /** Stops the server and awaits its exit; the next `address()` starts a new one. */
    stop: (onlyAddress?: JobServerAddress) => Promise<void>;
    /** The current desktop mode for a new WGS Extract job, independent of the listener's lifetime. */
    networkMode?: () => Promise<NetworkMode>;
    startupLog?: () => readonly StartupEntry[];
}

type StartupEntry = "starting" | "ready" | "timed_out" | "exited" | "refused" | "incompatible" | "failed";

/**
 * Runs the bundle's job server command through `runProcess`, so shutdown and bundle
 * reloads terminate it with every other process. A server that exits is started again
 * on next use.
 */
export function createJobServer(
    spec: JobServerSpec,
    bundleRoot: string,
    runProcess: RunProcess,
    readMode?: () => Promise<NetworkMode>,
    options?: JobServerOptions,
): JobServer {
    const networkMode = isWgsExtractCli(spec.command.executable, spec.command.arguments) ? readMode : undefined;
    const stopTimeoutMs = options?.stopTimeoutMs ?? defaultStopTimeoutMs;
    let starting: Promise<JobServerAddress | undefined> | undefined;
    let stopper: AbortController | undefined;
    let currentAddress: JobServerAddress | undefined;
    let activeRun: { controller: AbortController; done: Promise<void> } | undefined;
    let stopping: Promise<void> | undefined;
    let stoppingAddress: JobServerAddress | undefined;
    const log: StartupEntry[] = [];
    const record = (entry: StartupEntry) => {
        if (log.at(-1) === entry) return;
        log.push(entry);
        if (log.length > 12) log.shift();
    };

    async function start(env: NodeJS.ProcessEnv): Promise<JobServerAddress | undefined> {
        const controller = new AbortController();
        let resolveDone!: () => void;
        const done = new Promise<void>((resolve) => { resolveDone = resolve; });
        const run = { controller, done };
        stopper = controller;
        activeRun = run;
        const clearCurrent = () => {
            if (stopper === controller) {
                starting = undefined;
                stopper = undefined;
                currentAddress = undefined;
                activeRun = undefined;
            }
        };
        let rendered: ReturnType<typeof renderedCommand>;
        let executable: string;
        try {
            // {{appPid}} lets the server exit when the app dies, even when it is killed.
            rendered = renderedCommand(spec.command, { bundleRootPath: bundleRoot, homePath: homedir(), fieldValues: { appPid: String(process.pid) } });
            executable = isPlatformScriptReference(rendered.executable, bundleRoot)
                ? await resolvePlatformScriptPath(rendered.executable, bundleRoot)
                : rendered.executable;
        } catch (error) {
            clearCurrent();
            resolveDone();
            throw error;
        }
        if (controller.signal.aborted || stopper !== controller) {
            clearCurrent();
            resolveDone();
            return undefined;
        }
        const timeoutMs = (spec.startupTimeoutSeconds ?? defaultStartupTimeoutSeconds) * 1000;
        return new Promise((resolve) => {
            let pending = "";
            let announced = false;
            const fail = (entry: StartupEntry, reason: string) => {
                clearTimeout(timer);
                if (!announced) {
                    announced = true;
                    if (stopper === controller) record(entry);
                    console.warn(`Job server unavailable: ${reason}`);
                    controller.abort();
                    resolve(undefined);
                }
            };
            const timer = setTimeout(() => fail("timed_out", `no ready line within ${timeoutMs / 1000} seconds`), timeoutMs);
            const onStdout = (text: string) => {
                if (announced || stopper !== controller) {
                    return;
                }
                // Wrapper scripts may print other lines first.
                const lines = (pending + text).split("\n");
                pending = (lines.pop() ?? "").slice(-64 * 1024);
                for (const line of lines) {
                    const refusal = startupError(line);
                    if (refusal) {
                        fail("refused", `refused to start: ${refusal}`);
                        return;
                    }
                    const address = readyAddress(line);
                    if (address) {
                        currentAddress = address;
                        record("ready");
                        announced = true;
                        clearTimeout(timer);
                        resolve(address);
                        return;
                    }
                }
            };
            const args = rendered.arguments ?? [];
            // The listener never transfers data. Its floor must allow all modes so
            // new jobs can tighten or relax their own policy without restarting it.
            runProcess(executable, networkMode ? cliNetworkArguments(args, "full") : args, {
                cwd: bundleRoot,
                env,
                signal: controller.signal,
                maxOutputBytes: 64 * 1024,
                onStdout,
                onTerminated: () => {
                    if (stopper === controller && !controller.signal.aborted) record("exited");
                    announced = true;
                    clearTimeout(timer);
                    clearCurrent();
                    resolve(undefined);
                },
            })
                .then((result) => fail("exited", `exited with code ${result.exitCode ?? result.signal}: ${result.stderr.trim().slice(-500)}`))
                .catch((error: unknown) => fail("failed", errorMessage(error)))
                .finally(() => {
                    clearCurrent();
                    resolveDone();
                });
        });
    }

    return {
        ...(networkMode ? { networkMode } : {}),
        activeAddress: () => currentAddress,
        startupLog: () => [...log],
        address: () => {
            const env = { ...process.env, ...bundleEnvironment(bundleRoot) };
            // This CLI cannot apply per-job network modes. Use the guarded command fallback.
            if (networkMode && isLegacyBundledCli(spec.command.executable, spec.command.arguments ?? [], env, bundleRoot)) {
                record("incompatible");
                return Promise.resolve(undefined);
            }
            if (!starting) {
                const waitStop = stopping;
                record("starting");
                const attempt: Promise<JobServerAddress | undefined> = (
                    waitStop
                        ? waitStop.then(() => (starting === attempt ? start(env) : undefined))
                        : start(env)
                ).catch((error: unknown) => {
                    if (starting === attempt) {
                        starting = undefined;
                        stopper = undefined;
                        activeRun = undefined;
                        record("failed");
                    }
                    console.warn(`Job server unavailable: ${errorMessage(error)}`);
                    return undefined;
                });
                starting = attempt;
            }
            return starting;
        },
        stop: (onlyAddress) => {
            if (onlyAddress && currentAddress !== onlyAddress) {
                return stopping && stoppingAddress === onlyAddress ? stopping : Promise.resolve();
            }
            const run = activeRun;
            if (!run) {
                starting = undefined;
                stopper = undefined;
                currentAddress = undefined;
                return stopping ?? Promise.resolve();
            }
            const stoppedAddress = currentAddress;
            starting = undefined;
            stopper = undefined;
            currentAddress = undefined;
            activeRun = undefined;
            run.controller.abort();
            let timer: NodeJS.Timeout | undefined;
            const waitExit = Promise.race([
                run.done,
                new Promise<void>((_resolve, reject) => {
                    timer = setTimeout(() => {
                        reject(new Error(`Timed out waiting for job server to stop after ${stopTimeoutMs} ms.`));
                    }, stopTimeoutMs);
                    timer.unref();
                }),
            ]).finally(() => {
                clearTimeout(timer);
                if (stopping === waitExit) {
                    stopping = undefined;
                    stoppingAddress = undefined;
                }
            });
            stopping = waitExit;
            stoppingAddress = stoppedAddress;
            return waitExit;
        },
    };
}

/** The message of an `{"error": {"message": ...}}` line, printed by a server that can't start. */
function startupError(line: string): string | undefined {
    try {
        const value: unknown = JSON.parse(line);
        if (value && typeof value === "object" && "error" in value) {
            const { error } = value;
            if (typeof error === "string") {
                return error;
            }
            if (error && typeof error === "object" && "message" in error && typeof error.message === "string") {
                return error.message;
            }
        }
    }
    catch {
        // Not JSON.
    }
    return undefined;
}

function readyAddress(line: string): JobServerAddress | undefined {
    try {
        const value: unknown = JSON.parse(line);
        if (value && typeof value === "object" && "url" in value && "token" in value) {
            const { url, token } = value;
            const local = typeof url === "string" ? localJobServerURL(url) : undefined;
            if (local && typeof token === "string" && token) {
                return {
                    url: local,
                    token,
                    clientJobIDs: "client_job_ids" in value && value.client_job_ids === true,
                    ...("reference_removal" in value && value.reference_removal === true ? { referenceRemoval: true } : {}),
                    destructiveAllowed: "destructive_allowed" in value && value.destructive_allowed === true,
                    offlineJobRerun: "offline_job_rerun" in value && value.offline_job_rerun === true,
                    guardedJobRerun: "guarded_job_rerun" in value && value.guarded_job_rerun === true,
                    guardedPublicDownload: "guarded_public_download" in value && value.guarded_public_download === true,
                    concurrentJobEvents: "concurrent_job_events" in value && value.concurrent_job_events === true,
                };
            }
        }
    }
    catch {
        // Not JSON; reported by the caller.
    }
    return undefined;
}
