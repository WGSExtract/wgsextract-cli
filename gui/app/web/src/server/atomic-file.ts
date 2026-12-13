import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { mkdir, open, realpath, rename, rm, stat } from "node:fs/promises";
import path from "node:path";
import { errnoCode } from "./errors.js";

// Windows refuses to replace a file another process has open for a moment (the CLI reading its
// config, an antivirus or indexer scanning it), and the rename fails with one of these.
const transientReplaceCodes = new Set(["EPERM", "EACCES", "EBUSY"]);
const replaceRetryDelaysMs = [10, 20, 40, 80, 160, 320, 640, 800];

async function renameReplacing(from: string, to: string, platform: NodeJS.Platform = process.platform) {
    for (let attempt = 0; ; attempt++) {
        try {
            await rename(from, to);
            return;
        }
        catch (error) {
            const delay = replaceRetryDelaysMs[attempt];
            if (platform !== "win32" || delay == null || !transientReplaceCodes.has(errnoCode(error) ?? "")) {
                throw error;
            }
            await new Promise((resolve) => setTimeout(resolve, delay));
        }
    }
}

async function syncDirectoryBestEffort(directory: string) {
    if (process.platform === "win32") {
        return;
    }
    let handle;
    try {
        handle = await open(directory, "r");
        await handle.sync();
    }
    catch {
        // Virtual or non-POSIX mounts may not support fsync on directory descriptors.
    }
    finally {
        await handle?.close().catch(() => undefined);
    }
}

export interface AtomicWriteOptions {
    mode?: number;
}

/**
 * Writes via an exclusively created sibling temp file, fsyncs its data, and atomically renames it into
 * place so readers never observe a truncated or empty file after a crash. Symlinks are resolved first
 * and an existing file's permissions are kept unless an explicit POSIX `mode` is given.
 */
export async function writeFileAtomically(filePath: string, contents: string, options?: AtomicWriteOptions) {
    const target = await realpath(filePath).catch((error) => {
        if (errnoCode(error) === "ENOENT") {
            return filePath;
        }
        throw error;
    });
    const explicitMode = process.platform === "win32" ? undefined : options?.mode;
    const existingMode = explicitMode == null
        ? await stat(target).then((info) => info.mode & 0o7777, () => undefined)
        : undefined;
    const fileMode = explicitMode ?? existingMode;
    await mkdir(path.dirname(target), { recursive: true });
    const temporaryPath = `${target}.${process.pid}.${randomUUID()}.tmp`;
    const openFlags = constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | (constants.O_NOFOLLOW ?? 0);
    let created = false;
    try {
        const handle = await open(temporaryPath, openFlags, fileMode ?? 0o666);
        created = true;
        try {
            await handle.writeFile(contents, "utf8");
            if (process.platform !== "win32" && fileMode != null) {
                await handle.chmod(fileMode);
            }
            // Flush data blocks before rename so a power loss cannot leave a 0-byte config file.
            await handle.sync();
        }
        catch (error) {
            await handle.close().catch(() => undefined);
            throw error;
        }
        await handle.close();
        await renameReplacing(temporaryPath, target);
        created = false;
        await syncDirectoryBestEffort(path.dirname(target));
    }
    catch (error) {
        if (created) {
            await rm(temporaryPath, { force: true });
        }
        throw error;
    }
}
