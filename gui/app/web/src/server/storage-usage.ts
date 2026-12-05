import { lstat, readdir, realpath, stat } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { configEditorControls } from "../../../shared/rendering.js";
import type { BundleManifest, StorageSummaryResponse, StorageUsageEntry } from "../../../shared/types.js";
import { isSameOrInsidePath } from "../../../shared/workspace-paths.js";
import { loadBundleState } from "./bundle-state.js";
import { initialConfigFilePaths, initialConfigValues } from "./config-store.js";
import { appSupportDirectory, expandWorkspaceToken } from "./paths.js";
import { usersWorkspaceFor } from "./users-workspace.js";

async function canonicalPath(target: string): Promise<string> {
    const resolved = path.resolve(target);
    try {
        return await realpath(resolved);
    } catch {
        return resolved;
    }
}

function sameResolvedPath(left: string, right: string): boolean {
    return isSameOrInsidePath(left, right) && isSameOrInsidePath(right, left);
}

/**
 * Async recursive regular-file byte sum. Follows a symlinked root directory itself
 * (via `realpath`/`stat`) while skipping descendant symlinks to avoid cycles, and
 * deduplicates multi-link hardlinks by 64-bit `(dev, ino)` so Pixi/Conda envs are
 * not over-counted.
 */
export async function directorySizeBytes(
    rootPath: string,
    excludePaths: readonly string[] = [],
    seenInodes: Set<string> = new Set(),
): Promise<number> {
    if (!rootPath) return 0;
    const resolvedRoot = await canonicalPath(rootPath);
    const excluded = await Promise.all(excludePaths.filter(Boolean).map((entry) => canonicalPath(entry)));
    if (excluded.some((skip) => isSameOrInsidePath(skip, resolvedRoot))) return 0;
    let rootStat;
    try {
        rootStat = await stat(resolvedRoot, { bigint: true });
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
                    total += countFileSize(await lstat(child, { bigint: true }), seenInodes);
                } catch {
                    // Ignore transient files deleted mid-scan.
                }
            }
        }
    }
    return total;
}

function countFileSize(info: { size: bigint; nlink: bigint; dev: bigint; ino: bigint }, seenInodes: Set<string>): number {
    if (info.nlink > 1n && info.ino !== 0n) {
        const inodeKey = `${info.dev}:${info.ino}`;
        if (seenInodes.has(inodeKey)) return 0;
        seenInodes.add(inodeKey);
    }
    return Number(info.size);
}

export async function resolveMovableFolders(manifest: BundleManifest, bundleRoot: string): Promise<Record<string, string>> {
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

    const [appCanon, runtimeCanon, workspaceCanon, movableFolders] = await Promise.all([
        canonicalPath(appSupport),
        canonicalPath(runtimeRoot),
        canonicalPath(workspaceRoot),
        resolveMovableFolders(manifest, bundleRoot),
    ]);

    // Exclude runtimeRoot and workspaceRoot from appData when nested so nothing is double-counted;
    // when WGSEXTRACT_APP_DIR points outside appSupport, any leftover bundled runtime stays counted in appData.
    const appDataExcludes = [runtimeCanon, workspaceCanon].filter((candidate) => !sameResolvedPath(candidate, appCanon));
    const runtimeExcludes = sameResolvedPath(runtimeCanon, workspaceCanon) ? [] : [workspaceCanon];

    const [appDataBytes, runtimeBytes, workspaceBytes] = await Promise.all([
        directorySizeBytes(appCanon, appDataExcludes),
        directorySizeBytes(runtimeCanon, runtimeExcludes),
        directorySizeBytes(workspaceCanon),
    ]);

    const appData: StorageUsageEntry = { path: appSupport, bytes: appDataBytes };
    const runtime: StorageUsageEntry = { path: runtimeRoot, bytes: runtimeBytes };
    const workspace: StorageUsageEntry = { path: workspaceRoot, bytes: workspaceBytes };

    const folders: Record<string, StorageUsageEntry> = {};
    const externalCandidates: Array<{ canon: string; bytes: number }> = [];
    const folderCanons = await Promise.all(Object.entries(movableFolders).map(async ([key, resolved]) => ({ key, resolved, canon: await canonicalPath(resolved) })));
    // Each folder counts only its own files: another folder kept inside it (the WGSE v4 reference/genomes
    // layout, say) is measured and shown as itself, not again as part of its parent.
    const measured = await Promise.all(folderCanons.map(async ({ key, resolved, canon }) => {
        const nested = folderCanons
            .filter((other) => other.key !== key && !sameResolvedPath(other.canon, canon) && isSameOrInsidePath(canon, other.canon))
            .map((other) => other.canon);
        const bytes = await directorySizeBytes(canon, nested);
        return { key, canon, entry: { path: resolved, bytes } };
    }));
    const coreCanons = [appCanon, runtimeCanon, workspaceCanon];
    for (const { key, canon, entry } of measured) {
        folders[key] = entry;
        if (!coreCanons.some((root) => isSameOrInsidePath(root, canon))) {
            externalCandidates.push({ canon, bytes: entry.bytes });
        }
    }

    // Deduplicate external folders (case-insensitively on Windows), reusing measured bytes
    // unless a core root sits inside the external folder and must be excluded.
    const topExternal = externalCandidates.filter((candidate, index) => !externalCandidates.some((other, otherIndex) => {
        if (index === otherIndex) return false;
        if (sameResolvedPath(other.canon, candidate.canon)) return otherIndex < index;
        return isSameOrInsidePath(other.canon, candidate.canon);
    }));
    // A folder's measured bytes leave out the folders kept inside it, so its share adds theirs back.
    const uniqueExternal = externalCandidates.filter((candidate, index) =>
        !externalCandidates.some((other, otherIndex) => otherIndex < index && sameResolvedPath(other.canon, candidate.canon)));
    const externalContributions = await Promise.all(
        topExternal.map((folder) => (
            coreCanons.some((root) => isSameOrInsidePath(folder.canon, root))
                ? directorySizeBytes(folder.canon, coreCanons)
                : Promise.resolve(uniqueExternal
                    .filter((candidate) => isSameOrInsidePath(folder.canon, candidate.canon))
                    .reduce((sum, candidate) => sum + candidate.bytes, 0))
        )),
    );
    const appContribution = sameResolvedPath(appCanon, runtimeCanon) || sameResolvedPath(appCanon, workspaceCanon) ? 0 : appDataBytes;
    const runtimeContribution = sameResolvedPath(runtimeCanon, workspaceCanon) ? 0 : runtimeBytes;
    const totalBytes = appContribution + runtimeContribution + workspaceBytes + externalContributions.reduce((sum, bytes) => sum + bytes, 0);
    return { appData, runtime, workspace, totalBytes, folders };
}
