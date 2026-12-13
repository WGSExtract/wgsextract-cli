import { AsyncLocalStorage } from "node:async_hooks";
import { randomUUID } from "node:crypto";
import { watch, type FSWatcher } from "node:fs";
import { lstat, mkdir, readdir, realpath, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { errnoCode, HttpError } from "./errors.js";
import { applicationSupportDirectory, defaultAppDataName } from "./paths.js";

type Activity = "use" | "move";
const lease = new AsyncLocalStorage<{ kind: Activity; active: boolean }>();
const markerName = /^(use|move)-([1-9]\d*)-[a-f0-9-]+$/;
const workspaceMoveStartListeners = new Set<() => void>();
const foreignMovePollMs = 100;
let moveWatcher: FSWatcher | undefined;
let moveWatcherDirectory: string | undefined;
let movePollTimer: ReturnType<typeof setInterval> | undefined;
let checkingMoveMarkers = false;
let recheckMoveMarkers = false;
const notifiedForeignMarkers = new Map<string, WeakSet<() => void>>();

function isProcessAlive(pid: number): boolean {
    try {
        process.kill(pid, 0);
        return true;
    } catch (error) {
        if (errnoCode(error) === "ESRCH") return false;
        if (errnoCode(error) === "EPERM" || errnoCode(error) === "EACCES") return true;
        throw error;
    }
}

function notifyMoveListeners(listeners: Iterable<() => void>) {
    for (const listener of listeners) {
        try {
            listener();
        } catch {
            // Best effort: closing an observer must not abort the workspace move.
        }
    }
}

function attachMoveWatcher(directory: string) {
    // On Windows, fs.watch opens a ReadDirectoryChangesW directory handle that can
    // hold the activity folder open during teardown; rely on the 100ms poll timer instead.
    if (process.platform === "win32") return;
    if (moveWatcher && moveWatcherDirectory === directory) return;
    moveWatcher?.close();
    moveWatcher = undefined;
    moveWatcherDirectory = undefined;
    try {
        const watcher = watch(directory, (_eventType, filename) => {
            if (!filename || filename.startsWith("move-")) {
                void checkCrossProcessMoveMarkers();
            }
        });
        watcher.on("error", () => {
            if (moveWatcher === watcher) {
                moveWatcher.close();
                moveWatcher = undefined;
                moveWatcherDirectory = undefined;
            }
        });
        watcher.unref();
        moveWatcher = watcher;
        moveWatcherDirectory = directory;
    } catch {
        // Directory may not exist yet or watching may be unavailable; polling retries.
    }
}

async function checkCrossProcessMoveMarkers() {
    if (workspaceMoveStartListeners.size === 0) return;
    if (checkingMoveMarkers) {
        recheckMoveMarkers = true;
        return;
    }
    checkingMoveMarkers = true;
    try {
        do {
            recheckMoveMarkers = false;
            if (workspaceMoveStartListeners.size === 0) break;
            const directory = workspaceActivityDirectory();
            let entries: string[];
            try {
                entries = await readdir(directory);
            } catch (error) {
                const code = errnoCode(error);
                if (code === "ENOENT" || code === "ENOTDIR") {
                    notifiedForeignMarkers.clear();
                    continue;
                }
                throw error;
            }
            const activeForeignMarkers = new Set<string>();
            for (const entry of entries) {
                const match = markerName.exec(entry);
                if (!match || match[1] !== "move") continue;
                const pid = Number(match[2]);
                if (pid === process.pid) continue;
                if (!isProcessAlive(pid)) continue;
                activeForeignMarkers.add(entry);
            }
            for (const seen of notifiedForeignMarkers.keys()) {
                if (!activeForeignMarkers.has(seen)) notifiedForeignMarkers.delete(seen);
            }
            for (const marker of activeForeignMarkers) {
                let notified = notifiedForeignMarkers.get(marker);
                if (!notified) {
                    notified = new WeakSet<() => void>();
                    notifiedForeignMarkers.set(marker, notified);
                }
                const pending: (() => void)[] = [];
                for (const listener of [...workspaceMoveStartListeners]) {
                    if (notified.has(listener)) continue;
                    notified.add(listener);
                    pending.push(listener);
                }
                if (pending.length > 0) notifyMoveListeners(pending);
            }
        } while (recheckMoveMarkers);
    } catch {
        // Best effort: observation failures must not crash the server process.
    } finally {
        checkingMoveMarkers = false;
    }
}

function startMoveObserver() {
    const directory = workspaceActivityDirectory();
    attachMoveWatcher(directory);
    if (!movePollTimer) {
        movePollTimer = setInterval(() => {
            if (workspaceMoveStartListeners.size === 0) {
                stopMoveObserver();
                return;
            }
            attachMoveWatcher(workspaceActivityDirectory());
            void checkCrossProcessMoveMarkers();
        }, foreignMovePollMs);
        movePollTimer.unref();
    }
    void checkCrossProcessMoveMarkers();
}

function stopMoveObserver() {
    moveWatcher?.close();
    moveWatcher = undefined;
    moveWatcherDirectory = undefined;
    if (movePollTimer) {
        clearInterval(movePollTimer);
        movePollTimer = undefined;
    }
    notifiedForeignMarkers.clear();
}

/** Runs `listener` when a workspace move acquires its exclusive move lock, so long-lived streams can close cleanly. */
export function onWorkspaceMoveStart(listener: () => void): () => void {
    workspaceMoveStartListeners.add(listener);
    startMoveObserver();
    return () => {
        workspaceMoveStartListeners.delete(listener);
        if (workspaceMoveStartListeners.size === 0) stopMoveObserver();
    };
}

// Shared with Python, independent of the bundle and outside everything it moves.
export function workspaceActivityDirectory(): string {
    return path.join(applicationSupportDirectory(), defaultAppDataName, "workspace-activity");
}

function busy(kind: Activity) {
    return new HttpError(409, kind === "move" ? "workspaceMoveBusy" : "workspaceMoveInProgress");
}

export function withWorkspaceUse<T>(run: () => Promise<T>): Promise<T> {
    return withActivity("use", run);
}

export function withWorkspaceMove<T>(run: () => Promise<T>): Promise<T> {
    return withActivity("move", run);
}

/** A settings lock from an older writer is not a file the mover may carry. */
export function assertNotSettingsLock(file: string) {
    if (/^\..+\.toml\.lock(?:\.reclaim)?$/i.test(path.basename(file))) {
        throw settingsLocked(file);
    }
}

export async function assertSettingsFileUnlocked(file: string) {
    const target = await realpath(file).catch((error: unknown) => {
        if (errnoCode(error) === "ENOENT") return file;
        throw error;
    });
    const lock = path.join(path.dirname(target), `.${path.basename(target)}.lock`);
    for (const candidate of [lock, `${lock}.reclaim`]) {
        try {
            await lstat(candidate);
        } catch (error) {
            if (errnoCode(error) === "ENOENT") continue;
            throw error;
        }
        throw settingsLocked(candidate);
    }
}

function settingsLocked(file: string) {
    console.warn(`Settings are locked at ${file}`);
    return new HttpError(409, "workspaceMoveSettingsLocked");
}

async function withActivity<T>(kind: Activity, run: () => Promise<T>): Promise<T> {
    const outer = lease.getStore();
    if (outer?.active) {
        if (kind === "move" && outer.kind !== "move") throw busy(kind);
        return run();
    }
    const directory = workspaceActivityDirectory();
    const name = `${kind}-${process.pid}-${randomUUID()}`;
    const marker = path.join(directory, name);
    await mkdir(directory, { recursive: true, mode: 0o700 });
    // Publish first, then check: of two conflicting entrants, the later
    // publication necessarily checks while the earlier one's marker is visible.
    await writeFile(marker, "", { flag: "wx" });
    const entry = { kind, active: true };
    try {
        for (const other of await readdir(directory)) {
            if (other === name) continue;
            const match = markerName.exec(other);
            if (!match) continue;
            try {
                process.kill(Number(match[2]), 0);
            } catch (error) {
                if (errnoCode(error) === "ESRCH") {
                    await rm(path.join(directory, other), { force: true });
                    continue;
                }
                if (errnoCode(error) !== "EPERM" && errnoCode(error) !== "EACCES") throw error;
            }
            if (kind === "move" || match[1] === "move") throw busy(kind);
        }
        if (kind === "move") {
            notifyMoveListeners([...workspaceMoveStartListeners]);
        }
        return await lease.run(entry, run);
    } finally {
        entry.active = false;
        // Best effort: a leftover marker must not hide run()'s own error. A
        // dead process's marker is reclaimed by the next entrant.
        await rm(marker, { force: true, maxRetries: 3 }).catch((error: unknown) => {
            console.warn(`Could not remove workspace activity marker ${marker}: ${String(error)}`);
        });
    }
}
