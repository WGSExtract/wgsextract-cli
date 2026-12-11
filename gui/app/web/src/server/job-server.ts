import { homedir } from "node:os";
import { renderedCommand } from "../../../shared/rendering.js";
import type { JobServerSpec, RunProcess } from "../../../shared/types.js";
import { errorMessage, HttpError } from "./errors.js";
import type { JobServerAddress } from "./job-server-client.js";
import { bundleEnvironment } from "./paths.js";
import { isPlatformScriptReference, resolvePlatformScriptPath } from "./platform-scripts.js";
import { localJobServerURL } from "./local-job-server-url.js";
import type { NetworkMode } from "../../../shared/network-settings.js";
import { cliRemovalArguments } from "./allow-removals.js";
import { cliNetworkArguments, isLegacyBundledCli, isWgsExtractCli } from "./cli-network-policy.js";

const defaultStartupTimeoutSeconds = 60;
const defaultStopTimeoutMs = 5_000;

export interface JobServerOptions {
    /** How long `stop()` waits for the running process to exit before rejecting. */
    stopTimeoutMs?: number;
    /** Reads whether `[server].allow_removals` is opted in for launching the bundled WGS Extract CLI. */
    readAllowRemovals?: () => Promise<boolean>;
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

interface ServerRun {
    controller: AbortController;
    /** Resolves only once the spawned process's exit is confirmed (or spawn failed before a child started). */
    exited: Promise<void>;
    stopping: boolean;
    address?: JobServerAddress | undefined;
    retryStop?: (() => Promise<void>) | undefined;
}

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
    const isWgsCli = isWgsExtractCli(spec.command.executable, spec.command.arguments);
    const networkMode = isWgsCli ? readMode : undefined;
    const allowRemovalsReader = isWgsCli ? options?.readAllowRemovals : undefined;
    const stopTimeoutMs = options?.stopTimeoutMs ?? defaultStopTimeoutMs;
    let starting: Promise<JobServerAddress | undefined> | undefined;
    let currentAddress: JobServerAddress | undefined;
    let activeRun: ServerRun | undefined;
    let stopEpoch = 0;
    const log: StartupEntry[] = [];
    const record = (entry: StartupEntry) => {
        if (log.at(-1) === entry) return;
        log.push(entry);
        if (log.length > 12) log.shift();
    };

    function waitForExit(run: ServerRun, timeoutMs: number, message: string): Promise<void> {
        if (timeoutMs <= 0) {
            return Promise.reject(new HttpError(503, message, "job_server_stopping"));
        }
        let timer: NodeJS.Timeout | undefined;
        return Promise.race([
            run.exited,
            new Promise<void>((_resolve, reject) => {
                timer = setTimeout(() => {
                    reject(new HttpError(503, message, "job_server_stopping"));
                }, timeoutMs);
                timer.unref();
            }),
        ]).finally(() => clearTimeout(timer));
    }

    async function start(env: NodeJS.ProcessEnv): Promise<JobServerAddress | undefined> {
        const controller = new AbortController();
        let resolveExited!: () => void;
        const exited = new Promise<void>((resolve) => { resolveExited = resolve; });
        const run: ServerRun = { controller, exited, stopping: false };
        activeRun = run;
        const confirmExit = () => {
            if (activeRun === run) {
                starting = undefined;
                currentAddress = undefined;
                activeRun = undefined;
            }
            resolveExited();
        };
        let rendered: ReturnType<typeof renderedCommand>;
        let executable: string;
        let allowRemovals = false;
        try {
            // {{appPid}} lets the server exit when the app dies, even when it is killed.
            rendered = renderedCommand(spec.command, { bundleRootPath: bundleRoot, homePath: homedir(), fieldValues: { appPid: String(process.pid) } });
            executable = isPlatformScriptReference(rendered.executable, bundleRoot)
                ? await resolvePlatformScriptPath(rendered.executable, bundleRoot)
                : rendered.executable;
            allowRemovals = allowRemovalsReader ? await allowRemovalsReader().catch(() => false) : false;
        } catch (error) {
            if (activeRun === run && !run.stopping) record("failed");
            confirmExit();
            throw error;
        }
        if (controller.signal.aborted || activeRun !== run || run.stopping) {
            confirmExit();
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
                    if (activeRun === run && !run.stopping) record(entry);
                    console.warn(`Job server unavailable: ${reason}`);
                    if (activeRun === run) {
                        run.stopping = true;
                        starting = undefined;
                        currentAddress = undefined;
                    }
                    controller.abort();
                    resolve(undefined);
                }
            };
            const timer = setTimeout(() => fail("timed_out", `no ready line within ${timeoutMs / 1000} seconds`), timeoutMs);
            const onStdout = (text: string) => {
                if (announced || activeRun !== run || run.stopping) {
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
                        run.address = address;
                        record("ready");
                        announced = true;
                        clearTimeout(timer);
                        resolve(address);
                        return;
                    }
                }
            };
            const baseArgs = rendered.arguments ?? [];
            // The listener never transfers data. Its floor must allow all modes so
            // new jobs can tighten or relax their own policy without restarting it.
            const launchArgs = cliRemovalArguments(networkMode ? cliNetworkArguments(baseArgs, "full") : baseArgs, allowRemovals);
            const proc = runProcess(executable, launchArgs, {
                cwd: bundleRoot,
                env,
                signal: controller.signal,
                maxOutputBytes: 64 * 1024,
                onStdout,
                onTerminated: () => {
                    if (activeRun === run && !controller.signal.aborted) record("exited");
                    announced = true;
                    clearTimeout(timer);
                    confirmExit();
                    resolve(undefined);
                },
            });
            run.retryStop = proc.terminate;
            const settled = proc
                .then((result) => fail("exited", `exited with code ${result.exitCode ?? result.signal}: ${result.stderr.trim().slice(-500)}`))
                .catch((error: unknown) => fail("failed", errorMessage(error)));
            // Keep the run and startup barrier in place until the child's exit is actually confirmed,
            // even if `proc` settles early after a failed tree termination.
            const exitConfirmed = proc.exited
                ? Promise.allSettled([settled, proc.exited])
                : settled;
            void exitConfirmed.finally(confirmExit);
        });
    }

    return {
        ...(networkMode ? { networkMode } : {}),
        activeAddress: () => currentAddress,
        startupLog: () => [...log],
        address: async () => {
            const env = { ...process.env, ...bundleEnvironment(bundleRoot) };
            // This CLI cannot apply per-job network modes. Use the guarded command fallback.
            if (networkMode && isLegacyBundledCli(spec.command.executable, spec.command.arguments ?? [], env, bundleRoot)) {
                record("incompatible");
                return undefined;
            }
            if (activeRun?.stopping) {
                const epoch = stopEpoch;
                const deadline = Date.now() + stopTimeoutMs;
                while (activeRun?.stopping) {
                    const blocking = activeRun;
                    await waitForExit(blocking, deadline - Date.now(), "Job server is still stopping; please retry.");
                    if (stopEpoch !== epoch) {
                        return undefined;
                    }
                }
            }
            if (!starting) {
                record("starting");
                const attempt: Promise<JobServerAddress | undefined> = start(env).catch((error: unknown) => {
                    if (starting === attempt) {
                        starting = undefined;
                        currentAddress = undefined;
                    }
                    console.warn(`Job server unavailable: ${errorMessage(error)}`);
                    return undefined;
                });
                starting = attempt;
            }
            return starting;
        },
        stop: (onlyAddress) => {
            const run = activeRun;
            if (!run) {
                starting = undefined;
                currentAddress = undefined;
                return Promise.resolve();
            }
            if (onlyAddress && run.address !== onlyAddress) {
                return Promise.resolve();
            }
            const alreadyStopping = run.stopping;
            stopEpoch += 1;
            starting = undefined;
            currentAddress = undefined;
            if (!alreadyStopping) {
                run.stopping = true;
                run.controller.abort();
            } else {
                void run.retryStop?.().catch(() => undefined);
            }
            const message = alreadyStopping
                ? `Job server is still stopping; timed out after ${stopTimeoutMs} ms.`
                : `Timed out waiting for job server to stop after ${stopTimeoutMs} ms.`;
            return waitForExit(run, stopTimeoutMs, message);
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
                    ...("desktop_token" in value && typeof value.desktop_token === "string" && value.desktop_token
                        ? { desktopToken: value.desktop_token } : {}),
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
