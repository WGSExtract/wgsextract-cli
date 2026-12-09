import { spawn } from "node:child_process";
import { platform } from "node:os";
import { setTimeout as delay } from "node:timers/promises";
import { errnoCode, errorMessage } from "./errors.js";

const groupPollIntervalMs = 50;

/**
 * Terminates a spawned process and everything it started.
 *
 * POSIX children are spawned as process-group leaders, so the whole group gets
 * SIGTERM, then SIGKILL once `graceMs` passes without the group exiting.
 * Windows has no process groups; `taskkill /T /F` walks the tree instead.
 */
export async function terminateProcessTree(pid: number, graceMs: number, signal: AbortSignal): Promise<void> {
    if (platform() === "win32") {
        await taskkillTree(pid, signal);
        return;
    }
    signalGroup(pid, "SIGTERM");
    const deadline = Date.now() + graceMs;
    while (Date.now() < deadline) {
        if (!groupAlive(pid)) {
            return;
        }
        await delay(groupPollIntervalMs, undefined, { signal });
    }
    signalGroup(pid, "SIGKILL");
    while (groupAlive(pid)) {
        await delay(groupPollIntervalMs, undefined, { signal });
    }
}

function signalGroup(pid: number, signal: NodeJS.Signals) {
    try {
        process.kill(-pid, signal);
    }
    catch (error) {
        if (errnoCode(error) === "ESRCH") {
            return;
        }
        // The group may contain processes we may not signal (for example sudo); still signal our own child.
        try {
            process.kill(pid, signal);
        }
        catch (fallbackError) {
            if (errnoCode(fallbackError) !== "ESRCH") {
                console.warn(`Could not send ${signal} to ${pid}: ${errorMessage(fallbackError)}`);
            }
        }
    }
}

/**
 * Returns true when a POSIX process group headed by `pid` still has at least one
 * live member. On POSIX, spawned children are process-group leaders (`detached: true`),
 * so the kernel keeps PGID `pid` allocated (preventing PID reuse) until every process
 * in the group has exited. On Windows there are no POSIX process groups, so returns false.
 */
export function isProcessGroupAlive(pid: number): boolean {
    if (platform() === "win32") {
        return false;
    }
    return groupAlive(pid);
}

function groupAlive(pid: number): boolean {
    try {
        process.kill(-pid, 0);
        return true;
    }
    catch (error) {
        return errnoCode(error) === "EPERM";
    }
}

function taskkillTree(pid: number, signal: AbortSignal): Promise<void> {
    return new Promise((resolve) => {
        const killer = spawn("taskkill.exe", ["/PID", String(pid), "/T", "/F"], { stdio: "ignore", windowsHide: true, signal });
        killer.once("error", (error) => {
            if (!signal.aborted) {
                console.warn(`Could not run taskkill for ${pid}: ${errorMessage(error)}`);
            }
            resolve();
        });
        killer.once("exit", () => resolve());
    });
}
