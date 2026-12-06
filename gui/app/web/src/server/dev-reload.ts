import { randomUUID } from "node:crypto";
import { readdirSync, statSync, watch } from "node:fs";
import type { FSWatcher } from "node:fs";
import type { ServerResponse } from "node:http";
import path from "node:path";
import { errorMessage } from "./errors.js";

interface DevReloadOptions {
    enabled: boolean;
    distRoot: string;
    webRoot: string;
    platform?: NodeJS.Platform;
    pollIntervalMs?: number;
}

export function createDevReload({ enabled, distRoot, webRoot, platform = process.platform, pollIntervalMs }: DevReloadOptions) {
    const clients = new Set<ServerResponse>();
    const instanceId = randomUUID();
    let resolveWatcherReady: (() => void) | undefined;
    const watcherReady = new Promise<void>((resolve) => {
        resolveWatcherReady = resolve;
    });
    const markWatcherReady = () => {
        resolveWatcherReady?.();
        resolveWatcherReady = undefined;
    };
    return {
        instanceId,
        watcherReady,
        addClient(response: ServerResponse) {
            response.writeHead(200, {
                "content-type": "text/event-stream; charset=utf-8",
                "cache-control": "no-cache",
                connection: "keep-alive",
            });
            response.write(`event: ready\ndata: ${instanceId}\n\n`);
            clients.add(response);
            response.on("close", () => clients.delete(response));
        },
        installWatcher() {
            if (!enabled) {
                markWatcherReady();
                return () => { };
            }
            if (platform === "win32") {
                const intervalMs = resolvePollingIntervalMs(pollIntervalMs, process.env.WEBUI_DEV_RELOAD_POLL_INTERVAL_MS);
                const close = installPollingWatcher([path.join(distRoot, "web", "src", "client"), path.join(distRoot, "shared")], webRoot, clients, intervalMs);
                markWatcherReady();
                return close;
            }
            const installedWatchers: FSWatcher[] = [];
            for (const directory of [path.join(distRoot, "web", "src", "client"), path.join(distRoot, "shared"), webRoot]) {
                try {
                    const directories = watchedDirectories(directory, webRoot);
                    const watchers = directories.map((watchedDirectory) => watch(watchedDirectory, {
                        persistent: false,
                        recursive: false,
                    }, (_event, fileName) => {
                        const name = String(fileName ?? "");
                        if (directory === webRoot && !["index.html", "styles.css"].includes(name)) {
                            return;
                        }
                        notifyClients(clients);
                    }));
                    installedWatchers.push(...watchers);
                }
                catch (error) {
                    console.warn(`Could not watch ${directory}: ${errorMessage(error)}`);
                }
            }
            const close = () => {
                installedWatchers.splice(0).forEach((watcher) => watcher.close());
                process.off("exit", close);
            };
            process.once("exit", close);
            markWatcherReady();
            return close;
        },
    };
}

function installPollingWatcher(sourceDirectories: string[], webRoot: string, clients: Set<ServerResponse>, pollIntervalMs: number) {
    let previousSnapshot = pollingSnapshot(sourceDirectories, webRoot);
    const interval = setInterval(() => {
        const nextSnapshot = pollingSnapshot(sourceDirectories, webRoot);
        if (nextSnapshot !== previousSnapshot) {
            previousSnapshot = nextSnapshot;
            notifyClients(clients);
        }
    }, pollIntervalMs);
    interval.unref();
    const close = () => {
        clearInterval(interval);
        process.off("exit", close);
    };
    process.once("exit", close);
    return close;
}

function resolvePollingIntervalMs(override: number | undefined, value: string | undefined) {
    if (override !== undefined && Number.isFinite(override) && override > 0) {
        return override;
    }
    if (value === undefined) {
        return 500;
    }
    const interval = Number(value);
    return Number.isFinite(interval) && interval >= 100 ? interval : 500;
}

function pollingSnapshot(sourceDirectories: string[], webRoot: string) {
    const entries: string[] = [];
    for (const directory of sourceDirectories) {
        entries.push(...recursiveFileSnapshot(directory));
    }
    for (const fileName of ["index.html", "styles.css"]) {
        entries.push(...fileSnapshot(path.join(webRoot, fileName)));
    }
    return entries.sort().join("\n");
}

function recursiveFileSnapshot(directory: string): string[] {
    const entries: string[] = [];
    try {
        for (const entry of readdirSync(directory, { withFileTypes: true })) {
            const entryPath = path.join(directory, entry.name);
            if (entry.isDirectory()) {
                entries.push(...recursiveFileSnapshot(entryPath));
            }
            else if (entry.isFile()) {
                entries.push(...fileSnapshot(entryPath));
            }
        }
    }
    catch (error) {
        entries.push(`${directory}:missing:${errorMessage(error)}`);
    }
    return entries;
}

function fileSnapshot(filePath: string) {
    try {
        const stat = statSync(filePath);
        return [`${filePath}:${stat.mtimeMs}:${stat.size}`];
    }
    catch (error) {
        return [`${filePath}:missing:${errorMessage(error)}`];
    }
}

function watchedDirectories(directory: string, webRoot: string): string[] {
    if (directory === webRoot) {
        return [directory];
    }
    return recursiveDirectories(directory);
}

function recursiveDirectories(directory: string): string[] {
    const directories = [directory];
    for (const entry of readdirSync(directory, { withFileTypes: true })) {
        if (entry.isDirectory()) {
            directories.push(...recursiveDirectories(path.join(directory, entry.name)));
        }
    }
    return directories;
}

function notifyClients(clients: Set<ServerResponse>) {
    for (const client of [...clients]) {
        client.write("event: reload\ndata: changed\n\n");
    }
}
