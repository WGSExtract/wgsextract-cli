import { execFile } from "node:child_process";
import type { BigIntStats } from "node:fs";
import { lstat, readlink } from "node:fs/promises";
import { homedir } from "node:os";
import { posix } from "node:path";
import { promisify } from "node:util";
import { looksCloudSynced, type CloudStorageAliases } from "../../../shared/storage-paths.js";

async function macMountTable(): Promise<string> {
    // macOS mount without arguments reads only the cached mount list.
    const { stdout } = await promisify(execFile)("/sbin/mount", [], { timeout: 2000, encoding: "utf8" });
    return stdout;
}

export async function cloudStorageAliases(): Promise<CloudStorageAliases | null> {
    if (process.platform !== "darwin") return null;
    try {
        const home = homedir();
        const folders = await macCloudStorageAliases(home, await macMountTable());
        return folders.length ? { home, folders } : null;
    }
    catch {
        return null;
    }
}

export async function macCloudStorageAliases(home: string, mountTable: string): Promise<string[]> {
    if (!posix.isAbsolute(home)) return [];
    const mounts = new Map<string, string>();
    for (const line of mountTable.split("\n")) {
        const match = / on (\/.*) \(([^,)]+)/.exec(line);
        if (match?.[1] && match[2]) mounts.set(match[1], match[2]);
    }
    const inspected = new Map<string, Promise<BigIntStats | undefined>>();
    // Inspect only the well-known local home entries, not the selected path.
    // Refuse to descend through intermediate symlinks or nonlocal mounts.
    function localEntry(path: string): Promise<BigIntStats | undefined> {
        const cached = inspected.get(path);
        if (cached) return cached;
        const check = (async () => {
            if (!isLocal(path, mounts)) return undefined;
            if (path !== "/" && !(await localEntry(posix.dirname(path)))?.isDirectory()) return undefined;
            return lstat(path, { bigint: true });
        })().catch(() => undefined);
        inspected.set(path, check);
        return check;
    }
    const aliases: string[] = [];
    for (const name of ["Desktop", "Documents"]) {
        const folder = posix.join(home, name);
        const entry = await localEntry(folder);
        if (entry?.isSymbolicLink()) {
            const target = await readlink(folder).catch(() => "");
            if (target && looksCloudSynced(posix.resolve(home, target))) aliases.push(folder);
        }
        else if (entry?.isDirectory()) {
            const synced = await localEntry(posix.join(home, "Library/Mobile Documents/com~apple~CloudDocs", name));
            if (synced?.dev === entry.dev && synced.ino === entry.ino) aliases.push(folder);
        }
    }
    return aliases;
}

function isLocal(path: string, mounts: Map<string, string>): boolean {
    for (let folder = path;; folder = posix.dirname(folder)) {
        const fs = mounts.get(folder);
        if (fs || folder === "/") return fs === "apfs" || fs === "hfs";
        if (posix.dirname(folder) === folder) return false;
    }
}
