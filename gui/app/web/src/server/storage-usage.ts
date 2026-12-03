import { lstat, readdir, stat } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { configEditorControls } from "../../../shared/rendering.js";
import type { BundleManifest, StorageSummaryResponse, StorageUsageEntry } from "../../../shared/types.js";
import { isSameOrInsidePath } from "../../../shared/workspace-paths.js";
import { loadBundleState } from "./bundle-state.js";
import { initialConfigFilePaths, initialConfigValues } from "./config-store.js";
import { appSupportDirectory, expandWorkspaceToken } from "./paths.js";
import { usersWorkspaceFor } from "./users-workspace.js";

function sameResolvedPath(left: string, right: string): boolean {
    return isSameOrInsidePath(left, right) && isSameOrInsidePath(right, left);
}

/**
 * Async recursive regular-file byte sum. Follows a symlinked root directory itself
 * (via `stat`) while skipping descendant symlinks to avoid cycles, and deduplicates
 * multi-link hardlinks by `(dev, ino)` so Pixi/Conda envs are not over-counted.
 */
export async function directorySizeBytes(
    rootPath: string,
    excludePaths: readonly string[] = [],
    seenInodes: Set<string> = new Set(),
): Promise<number> {
    if (!rootPath) return 0;
    const resolvedRoot = path.resolve(rootPath);
    const excluded = excludePaths.map((entry) => path.resolve(entry));
    if (excluded.some((skip) => isSameOrInsidePath(skip, resolvedRoot))) return 0;
    let rootStat;
    try {
        rootStat = await stat(resolvedRoot);
    } catch {
        return 0;
    }
    if (rootStat.isFile()) return countFileSize(rootStat, seenInodes);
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
                    total += countFileSize(await lstat(child), seenInodes);
                } catch {
                    // Ignore transient files deleted mid-scan.
                }
            }
        }
    }
    return total;
}

function countFileSize(info: { size: number; nlink: number; dev: number; ino: number }, seenInodes: Set<string>): number {
    if (info.nlink > 1 && info.ino !== 0) {
        const inodeKey = `${info.dev}:${info.ino}`;
        if (seenInodes.has(inodeKey)) return 0;
        seenInodes.add(inodeKey);
    }
    return info.size;
}

async function resolveMovableFolders(manifest: BundleManifest, bundleRoot: string): Promise<Record<string, string>> {
    const bundleState = await loadBundleState(bundleRoot);
    const configPaths = initialConfigFilePaths(manifest, bundleState, bundleRoot);
    const configValues = await initialConfigValues(manifest, configPaths, bundleRoot);
    const home = homedir();
    const folders: Record<string, string> = {};
    for (const control of configEditorControls(manifest)) {
        for (const setting of control.settings ?? []) {
            if (setting.kind !== "path" || setting.moveContents !== true) continue;
            const key = setting.key ?? setting.id;
            const raw = String(configValues[`${control.id}.${setting.id}`] ?? setting.value ?? "").trim();
            if (!key || !raw) continue;
            const expandedTokens = expandWorkspaceToken(raw, bundleRoot);
            const expandedHome = /^~(?:[\\/]|$)/.test(expandedTokens)
                ? path.join(home, expandedTokens.slice(1))
                : expandedTokens;
            folders[key] = path.resolve(expandedHome);
        }
    }
    return folders;
}

/**
 * Disk usage breakdown for the Settings page derived strictly from server-known
 * roots and the bundle's saved config (never arbitrary client-supplied paths).
 */
export async function computeStorageSummary(
    manifest: BundleManifest,
    bundleRoot: string,
    appSupportRoot: string = appSupportDirectory(),
): Promise<StorageSummaryResponse> {
    const appSupport = path.resolve(appSupportRoot);
    const bundledRuntime = path.join(appSupport, "runtime");
    const activeAppDir = process.env.WGSEXTRACT_APP_DIR?.trim();
    const runtimeRoot = activeAppDir ? path.resolve(activeAppDir, ".pixi") : bundledRuntime;
    const workspaceRoot = path.resolve(usersWorkspaceFor(bundleRoot));

    // Exclude runtimeRoot and workspaceRoot from appData when nested so nothing is double-counted;
    // when WGSEXTRACT_APP_DIR points outside appSupport, any leftover bundled runtime stays counted in appData.
    const appDataExcludes = [runtimeRoot, workspaceRoot].filter((candidate) => !sameResolvedPath(candidate, appSupport));
    const runtimeExcludes = sameResolvedPath(runtimeRoot, workspaceRoot) ? [] : [workspaceRoot];

    const [appDataBytes, runtimeBytes, workspaceBytes, movableFolders] = await Promise.all([
        directorySizeBytes(appSupport, appDataExcludes),
        directorySizeBytes(runtimeRoot, runtimeExcludes),
        directorySizeBytes(workspaceRoot),
        resolveMovableFolders(manifest, bundleRoot),
    ]);

    const appData: StorageUsageEntry = { path: appSupport, bytes: appDataBytes };
    const runtime: StorageUsageEntry = { path: runtimeRoot, bytes: runtimeBytes };
    const workspace: StorageUsageEntry = { path: workspaceRoot, bytes: workspaceBytes };

    const folders: Record<string, StorageUsageEntry> = {};
    const externalPaths: string[] = [];
    const measured = await Promise.all(Object.entries(movableFolders).map(async ([key, resolved]) => {
        const bytes = await directorySizeBytes(resolved);
        return [key, { path: resolved, bytes }] as const;
    }));
    const coreRoots = [appSupport, runtimeRoot, workspaceRoot];
    for (const [key, entry] of measured) {
        folders[key] = entry;
        if (!coreRoots.some((root) => isSameOrInsidePath(root, entry.path))) {
            externalPaths.push(entry.path);
        }
    }

    // Deduplicate external folders (case-insensitively on Windows) and exclude core roots if an external folder is a parent.
    const topExternal = externalPaths.filter((candidate, index) => !externalPaths.some((other, otherIndex) => {
        if (index === otherIndex) return false;
        if (sameResolvedPath(other, candidate)) return otherIndex < index;
        return isSameOrInsidePath(other, candidate);
    }));
    const externalContributions = await Promise.all(
        topExternal.map((folderPath) => directorySizeBytes(folderPath, coreRoots)),
    );
    const totalBytes = appDataBytes + runtimeBytes + workspaceBytes + externalContributions.reduce((sum, bytes) => sum + bytes, 0);
    return { appData, runtime, workspace, totalBytes, folders };
}
