// Shared async offline disk-usage helpers for WGSExtract library list transforms.
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { lstat, readdir, realpath, stat } from "node:fs/promises";
import path from "node:path";

/** Canonical path via `realpath` with `path.resolve` fallback when the target does not exist. */
export async function canonicalPath(target) {
    const resolved = path.resolve(target);
    try {
        return await realpath(resolved);
    } catch {
        return resolved;
    }
}

export function pathKey(target) {
    const resolved = path.resolve(target);
    return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

export function pathContains(parent, candidate) {
    const rel = path.relative(pathKey(parent), pathKey(candidate));
    return rel === "" || (rel !== ".." && !rel.startsWith(`..${path.sep}`) && !path.isAbsolute(rel));
}

function countInodeSize(info, seenInodes) {
    if (info.nlink > 1n && info.ino !== 0n) {
        const key = `${info.dev}:${info.ino}`;
        if (seenInodes.has(key)) return 0;
        seenInodes.add(key);
    }
    return Number(info.size);
}

/**
 * Async recursive regular-file byte sum. Follows a symlinked root directory itself
 * (via `realpath`/`stat`) while skipping descendant symlinks to avoid cycles, excludes
 * canonical paths in `excludePaths`, and deduplicates hardlinks via `seenInodes`
 * using 64-bit `bigint` device/inode numbers.
 */
async function nodeDirectoryBytes(rootPath, { excludePaths = [], seenInodes = new Set() } = {}) {
    if (!rootPath || typeof rootPath !== "string") return 0;
    const resolvedRoot = await canonicalPath(rootPath);
    const excluded = await Promise.all(excludePaths.filter(Boolean).map((entry) => canonicalPath(entry)));
    if (excluded.some((skip) => pathContains(skip, resolvedRoot))) return 0;
    let rootStat;
    try {
        rootStat = await stat(resolvedRoot, { bigint: true });
    } catch {
        return 0;
    }
    if (rootStat.isFile()) return countInodeSize(rootStat, seenInodes);
    if (!rootStat.isDirectory()) return 0;
    let total = 0;
    // A Pixi environment holds thousands of files, and Windows takes about half a millisecond to
    // stat each one: keep several stats in flight instead of waiting for each in turn. Each file
    // is still counted once, so the total (and which hardlink counts) doesn't depend on the order.
    const run = limiter(scanConcurrency);
    async function walk(dir) {
        let entries;
        try {
            entries = await run(() => readdir(dir, { withFileTypes: true }));
        } catch {
            return;
        }
        const pending = [];
        for (const entry of entries) {
            if (entry.isSymbolicLink()) continue;
            const child = path.join(dir, entry.name);
            if (excluded.some((skip) => pathContains(skip, child))) continue;
            if (entry.isDirectory()) {
                pending.push(walk(child));
            } else if (entry.isFile()) {
                pending.push(run(() => lstat(child, { bigint: true })).then(
                    (info) => { total += countInodeSize(info, seenInodes); },
                    // Ignore files removed mid-scan.
                    () => { },
                ));
            }
        }
        await Promise.all(pending);
    }
    await walk(resolvedRoot);
    return total;
}

const execFileAsync = promisify(execFile);

/** Full native identities on Windows; an explicit legacy result if the bridge fails.
 * WGSEXTRACTD_BIN is the existing daemon override; otherwise use the installed PATH.
 * The daemon runs once per root, offline. No per-file processes or HTTP server.
 */
export async function recursiveDirectoryUsage(rootPath, {
    platform = process.platform,
    daemonPath = process.env.WGSEXTRACTD_BIN?.trim() || "wgsextractd",
    warn = console.warn,
    excludePaths = [],
    seenInodes = new Set(),
} = {}) {
    if (!rootPath || typeof rootPath !== "string") return { bytes: 0, identity: "full" };
    if (platform === "win32") {
        try {
            const root = await canonicalPath(rootPath);
            const excluded = await Promise.all(excludePaths.filter(Boolean).map(canonicalPath));
            const request = execFileAsync(daemonPath, ["disk-usage"], {
                windowsHide: true, maxBuffer: 64 * 1024 * 1024,
            });
            // execFile does not accept an input option. Ending stdin also lets the
            // daemon verify that this is exactly one JSON request.
            request.child.stdin.on("error", () => {}); // Early exit is reported by execFile.
            request.child.stdin.end(JSON.stringify({ root, excludePaths: excluded }));
            const { stdout } = await request;
            const result = JSON.parse(stdout);
            if (!Number.isFinite(result.bytes) || result.bytes < 0
                || !result.hardlinkSizes || typeof result.hardlinkSizes !== "object"
                || Array.isArray(result.hardlinkSizes)) throw new Error("invalid disk-usage response");
            const links = Object.entries(result.hardlinkSizes);
            if (links.some(([key, size]) => !/^\d+:\d+$/.test(key) || !Number.isFinite(size) || size < 0)) {
                throw new Error("invalid disk-usage identity");
            }
            let bytes = result.bytes;
            // A separate namespace prevents a full ID from aliasing a legacy
            // index if another root in this same display refresh used fallback.
            for (const [key, size] of links) {
                if (seenInodes.has(`full:${key}`)) bytes -= size;
            }
            if (bytes < 0) throw new Error("invalid disk-usage total");
            for (const [key] of links) seenInodes.add(`full:${key}`);
            return { bytes, identity: "full" };
        } catch {
            warn("Disk usage is using legacy file identity because the native query failed; hardlink totals may be inaccurate.");
            return { bytes: await nodeDirectoryBytes(rootPath, { excludePaths, seenInodes }), identity: "legacy" };
        }
    }
    return { bytes: await nodeDirectoryBytes(rootPath, { excludePaths, seenInodes }), identity: "full" };
}

/** Numeric compatibility entry point for the library transforms. */
export async function recursiveDirectoryBytes(rootPath, options = {}) {
    return (await recursiveDirectoryUsage(rootPath, options)).bytes;
}

const scanConcurrency = 32;

/** Runs at most `limit` of the given tasks at once, in the order they were queued. */
function limiter(limit) {
    let active = 0;
    // A cursor, not shift(): the queue can hold tens of thousands of stats, and shift() moves them all each time.
    let queue = [];
    let head = 0;
    const next = () => {
        if (active >= limit || head === queue.length) return;
        active += 1;
        const { task, resolve, reject } = queue[head];
        queue[head] = undefined;
        head += 1;
        if (head === queue.length) {
            queue = [];
            head = 0;
        }
        task().then(resolve, reject).finally(() => {
            active -= 1;
            next();
        });
    };
    return (task) => new Promise((resolve, reject) => {
        queue.push({ task, resolve, reject });
        next();
    });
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
