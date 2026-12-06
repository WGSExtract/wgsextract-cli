import { lstat, realpath } from "node:fs/promises";
import path from "node:path";
import { HttpError } from "./errors.js";
import { isMissingViewerPath } from "./viewer-files.js";

type Identity = { dev: bigint; ino: bigint };

function sameFile(a: Identity, b: Identity) {
    return a.dev === b.dev && a.ino === b.ino;
}

export function isLocalViewerPath(file: unknown): file is string {
    return typeof file === "string" && path.isAbsolute(file) && !file.includes("\0") &&
        !file.split(/[\\/]/).includes("..") && !/^[/\\]{2}/.test(file) &&
        (process.platform !== "win32" || /^[A-Za-z]:[\\/]/.test(file));
}

function directories(dir: string): string[] {
    const parents = [dir];
    for (let parent = path.dirname(dir); parent !== dir; parent = path.dirname(dir)) {
        parents.push(parent);
        dir = parent;
    }
    return parents;
}

async function directoryIdentity(dir: string): Promise<Identity | undefined> {
    let identity: Identity | undefined;
    for (const component of directories(dir).reverse()) {
        const info = await lstat(component, { bigint: true }).catch((error: unknown) => {
            if (isMissingViewerPath(error)) return undefined;
            throw error;
        });
        if (!info?.isDirectory()) return undefined;
        identity = info;
    }
    return identity?.ino ? identity : undefined;
}

/** Discovery returns canonical folders. Pin their identities without following replacement symlinks. */
export async function viewerScope(roots: unknown[]) {
    const pinned = new Map<number, { root: string; identity: Identity }[]>();
    for (const root of roots.filter(isLocalViewerPath).map((value) => path.resolve(value))) {
        const identity = await directoryIdentity(root);
        if (!identity) continue;
        const depth = directories(root).length - 1;
        const level = pinned.get(depth) ?? [];
        level.push({ root, identity });
        pinned.set(depth, level);
    }
    return async (file: string, allowIndexSymlink = false) => {
        if (!isLocalViewerPath(file)) throw new HttpError(403, "trackDenied");
        const canonical = await realpath(file);
        if (!isLocalViewerPath(canonical)) throw new HttpError(403, "trackDenied");
        const parents = directories(path.dirname(canonical)).reverse();
        for (const [depth, roots] of pinned) {
            const parent = parents[depth];
            if (parent === undefined) continue;
            const candidate = await lstat(parent, { bigint: true });
            if (!candidate.isDirectory()) continue;
            for (const { root, identity } of roots) {
                // Compare native identities, not case-folded strings: APFS and NTFS can be case-sensitive.
                if (!sameFile(candidate, identity)) continue;
                const current = await directoryIdentity(root);
                if (!current || !sameFile(current, identity)) continue;
                const link = await lstat(file);
                if (link.isFile()) return canonical;
                if (!allowIndexSymlink || !link.isSymbolicLink()) continue;
                const linkDirectory = await realpath(path.dirname(file));
                const linkRoot = isLocalViewerPath(linkDirectory) ? directories(linkDirectory).reverse()[depth] : undefined;
                if (!linkRoot) continue;
                const linkAncestor = await lstat(linkRoot, { bigint: true });
                if (linkAncestor.isDirectory() && sameFile(linkAncestor, identity) &&
                    (await lstat(canonical)).isFile()) return canonical;
            }
        }
        throw new HttpError(403, "trackDenied");
    };
}

export async function sameViewerOutput(expected: string, actual: string) {
    if (!isLocalViewerPath(expected)) return false;
    const recorded = path.resolve(expected);
    if (recorded === actual) return true;
    if (recorded.normalize("NFC").toLowerCase() !== actual.normalize("NFC").toLowerCase()) return false;
    try {
        const [saved, opened] = await Promise.all([lstat(recorded, { bigint: true }), lstat(actual, { bigint: true })]);
        return saved.isFile() && saved.ino !== 0n && sameFile(saved, opened);
    } catch (error) {
        if (isMissingViewerPath(error)) return false;
        throw error;
    }
}
