import { randomBytes } from "node:crypto";
import { lstat, open, rename, unlink } from "node:fs/promises";
import path from "node:path";
import type { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { errnoCode, HttpError } from "./errors.js";

/**
 * Save to the path the native dialog returned. The dialog already asked before
 * replacing a file, so a regular file is replaced, but only once the copy is
 * complete; a link or folder at that path is never followed or replaced.
 */
export async function saveArtifact(destination: string, source: Readable, signal: AbortSignal) {
    await refuseUnsafeDestination(destination);
    const partial = path.join(path.dirname(destination), `.${path.basename(destination)}.${randomBytes(6).toString("hex")}.partial`);
    const output = await open(partial, "wx", 0o600).catch(() => {
        throw new HttpError(400, "The selected file could not be created.");
    });
    try {
        await pipeline(source, output.createWriteStream(), { signal });
        await refuseUnsafeDestination(destination);
        await rename(partial, destination);
    } catch (error) {
        await unlink(partial).catch(() => undefined);
        if (error instanceof HttpError) throw error;
        throw new HttpError(500, "The file could not be saved.");
    }
}

async function refuseUnsafeDestination(destination: string) {
    const current = await lstat(destination).catch((error: unknown) => {
        if (errnoCode(error) === "ENOENT") return undefined;
        throw new HttpError(400, "The selected file could not be created.");
    });
    if (current && !current.isFile()) {
        throw new HttpError(409, "Choose a regular file; that path is a folder or link.", "save_destination_not_file");
    }
}
