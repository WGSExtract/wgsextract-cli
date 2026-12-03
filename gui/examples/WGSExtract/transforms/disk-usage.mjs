// Shared offline disk-usage helpers for WGSExtract library list transforms.
import { lstatSync, readdirSync } from "node:fs";
import path from "node:path";

/**
 * Total bytes of regular files inside `rootPath` (recursively), skipping symlinks
 * to avoid cycles or double-counting. Pass `excludeNames` (top-level folder names,
 * lower-cased) to omit a child folder reported by another page (such as `genomes`).
 */
export function recursiveDirectoryBytes(rootPath, { excludeNames = new Set() } = {}) {
    if (!rootPath || typeof rootPath !== "string") return 0;
    let rootStat;
    try {
        rootStat = lstatSync(rootPath);
    } catch {
        return 0;
    }
    if (rootStat.isFile()) return rootStat.size;
    if (!rootStat.isDirectory()) return 0;
    let total = 0;
    const stack = [[rootPath, true]];
    while (stack.length) {
        const [dir, isRoot] = stack.pop();
        let entries;
        try {
            entries = readdirSync(dir, { withFileTypes: true });
        } catch {
            continue;
        }
        for (const entry of entries) {
            if (entry.isSymbolicLink()) continue;
            if (isRoot && excludeNames.has(entry.name.toLowerCase())) continue;
            const child = path.join(dir, entry.name);
            if (entry.isDirectory()) {
                stack.push([child, false]);
            } else if (entry.isFile()) {
                try {
                    total += lstatSync(child).size;
                } catch {
                    // Ignore files removed mid-scan.
                }
            }
        }
    }
    return total;
}

/** Human-readable binary byte size (e.g. "0 B", "412.3 MB", "2.5 GB"). */
export function formatDiskBytes(bytes, { showZero = false } = {}) {
    if (!Number.isFinite(bytes) || bytes < 0) return "";
    if (bytes === 0) return showZero ? "0 B" : "";
    const units = [
        [1024 ** 4, "TB"],
        [1024 ** 3, "GB"],
        [1024 ** 2, "MB"],
        [1024, "KB"],
    ];
    for (const [scale, label] of units) {
        if (bytes >= scale) {
            return `${(bytes / scale).toFixed(bytes >= 1024 ** 4 ? 2 : 1)} ${label}`;
        }
    }
    return `${Math.round(bytes)} B`;
}
