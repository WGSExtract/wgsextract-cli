import { lstat, readdir } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import type { StorageSummaryResponse, StorageUsageEntry } from "../../../shared/types.js";
import { isSameOrInsidePath, resolveWorkspaceDisplayPath } from "../../../shared/workspace-paths.js";
import { appSupportDirectory } from "./paths.js";
import { usersWorkspaceFor } from "./users-workspace.js";

/** Async recursive regular-file byte sum, skipping symlinks and any excluded absolute paths. */
export async function directorySizeBytes(rootPath: string, excludePaths: readonly string[] = []): Promise<number> {
    if (!rootPath) return 0;
    const resolvedRoot = path.resolve(rootPath);
    const excluded = excludePaths.map((entry) => path.resolve(entry));
    let rootStat;
    try {
        rootStat = await lstat(resolvedRoot);
    } catch {
        return 0;
    }
    if (rootStat.isFile()) return rootStat.size;
    if (!rootStat.isDirectory()) return 0;
    let total = 0;
    const stack = [resolvedRoot];
    while (stack.length > 0) {
        const dir = stack.pop()!;
        let entries;
        try {
            entries = await readdir(dir, { withFileTypes: true });
        } catch {
            continue;
        }
        for (const entry of entries) {
            if (entry.isSymbolicLink()) continue;
            const child = path.join(dir, entry.name);
            if (excluded.some((skip) => isSameOrInsidePath(skip, child))) continue;
            if (entry.isDirectory()) {
                stack.push(child);
            } else if (entry.isFile()) {
                try {
                    total += (await lstat(child)).size;
                } catch {
                    // Ignore transient files deleted mid-scan.
                }
            }
        }
    }
    return total;
}

/**
 * Disk usage breakdown for the Settings page: GUI app data, active Pixi & CLI runtime,
 * Users Workspace, deduplicated total, and per-folder usage for movable workspace settings.
 */
export async function computeStorageSummary(
    bundleRoot: string,
    requestedFolders: Record<string, string> = {},
): Promise<StorageSummaryResponse> {
    const appSupport = path.resolve(appSupportDirectory());
    const bundledRuntime = path.join(appSupport, "runtime");
    const activeAppDir = process.env.WGSEXTRACT_APP_DIR?.trim();
    const runtimeRoot = activeAppDir
        ? path.resolve(activeAppDir, ".pixi")
        : bundledRuntime;
    const workspaceRoot = path.resolve(usersWorkspaceFor(bundleRoot));
    const roots = {
        bundle: bundleRoot,
        usersWorkspace: workspaceRoot,
        home: homedir(),
    };

    const [appDataBytes, runtimeBytes, workspaceBytes] = await Promise.all([
        directorySizeBytes(appSupport, [bundledRuntime]),
        directorySizeBytes(runtimeRoot),
        directorySizeBytes(workspaceRoot),
    ]);

    const appData: StorageUsageEntry = { path: appSupport, bytes: appDataBytes };
    const runtime: StorageUsageEntry = { path: runtimeRoot, bytes: runtimeBytes };
    const workspace: StorageUsageEntry = { path: workspaceRoot, bytes: workspaceBytes };

    const folders: Record<string, StorageUsageEntry> = {};
    const externalFolders: StorageUsageEntry[] = [];
    const seenRequested = Object.entries(requestedFolders).filter(([, value]) => typeof value === "string" && value.trim() !== "");
    const measured = await Promise.all(seenRequested.map(async ([key, rawValue]) => {
        const display = resolveWorkspaceDisplayPath(rawValue.trim(), roots);
        const expanded = /^~(?:[\\/]|$)/.test(display) ? path.join(roots.home, display.slice(1)) : display;
        const resolved = path.resolve(expanded);
        const bytes = await directorySizeBytes(resolved);
        return [key, { path: resolved, bytes }] as const;
    }));
    for (const [key, entry] of measured) {
        folders[key] = entry;
        if (!isSameOrInsidePath(workspaceRoot, entry.path) && !isSameOrInsidePath(appSupport, entry.path) && !isSameOrInsidePath(runtimeRoot, entry.path)) {
            externalFolders.push(entry);
        }
    }

    // Deduplicate any external folders nested inside another external folder before adding to total.
    const topExternal = externalFolders.filter((candidate, index) => !externalFolders.some((other, otherIndex) => {
        if (index === otherIndex) return false;
        if (other.path === candidate.path) return otherIndex < index;
        return isSameOrInsidePath(other.path, candidate.path);
    }));
    const totalBytes = appDataBytes + runtimeBytes + workspaceBytes + topExternal.reduce((sum, entry) => sum + entry.bytes, 0);
    return { appData, runtime, workspace, totalBytes, folders };
}
