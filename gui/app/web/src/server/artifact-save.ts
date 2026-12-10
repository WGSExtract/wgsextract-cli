import { randomBytes } from "node:crypto";
import { link, lstat, open, realpath, rename, unlink } from "node:fs/promises";
import path from "node:path";
import type { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { errnoCode, HttpError } from "./errors.js";

/**
 * Native dialogs already confirm replacement. Browser Save As only creates a
 * new file in the checked folder, and publishes it after the copy completes.
 */
export async function saveArtifact(destination: string, source: Readable, signal: AbortSignal, browser = false) {
    const folder = path.dirname(destination);
    const checkFolder = async () => {
        if (!browser) return;
        const canonical = await realpath(folder).catch(() => undefined);
        if (!canonical || path.relative(folder, canonical) !== "") {
            throw new HttpError(403, "This destination is not available in the allowed folders.");
        }
    };
    await checkFolder();
    await refuseUnsafeDestination(destination, browser);
    const partial = path.join(folder, `.${path.basename(destination)}.${randomBytes(6).toString("hex")}.partial`);
    const output = await open(partial, "wx", 0o600).catch(() => {
        throw new HttpError(400, "The selected file could not be created.");
    });
    try {
        await pipeline(source, output.createWriteStream(), { signal });
        await checkFolder();
        await refuseUnsafeDestination(destination, browser);
        if (browser) {
            await link(partial, destination).catch((error: unknown) => {
                if (errnoCode(error) === "EEXIST") throw destinationConflict();
                throw error;
            });
            await unlink(partial);
        } else await rename(partial, destination);
    } catch (error) {
        await unlink(partial).catch(() => undefined);
        if (error instanceof HttpError) throw error;
        throw new HttpError(500, "The file could not be saved.");
    }
}

async function refuseUnsafeDestination(destination: string, browser: boolean) {
    const current = await lstat(destination).catch((error: unknown) => {
        if (errnoCode(error) === "ENOENT") return undefined;
        throw new HttpError(400, "The selected file could not be created.");
    });
    if (current && browser) throw destinationConflict();
    if (current && !current.isFile()) {
        throw new HttpError(409, "Choose a regular file; that path is a folder or link.", "save_destination_not_file");
    }
}

function destinationConflict() {
    return new HttpError(409, "Choose a new file name; that path already exists.", "save_destination_exists");
}
