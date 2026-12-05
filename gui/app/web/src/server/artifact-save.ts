import { lstat, open, unlink } from "node:fs/promises";
import type { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { errnoCode, HttpError } from "./errors.js";

/** Never overwrite even if the chosen destination appeared after the dialog returned. */
export async function saveNewArtifact(destination: string, source: Readable, signal: AbortSignal) {
    const output = await open(destination, "wx", 0o600).catch((error) => {
        if (errnoCode(error) === "EEXIST") throw new HttpError(409, "Choose a new filename; that file already exists.");
        throw new HttpError(400, "The selected file could not be created.");
    });
    const identity = await output.stat({ bigint: true }).catch(() => undefined);
    const writer = output.createWriteStream();
    try {
        await pipeline(source, writer, { signal });
    } catch {
        const current = await lstat(destination, { bigint: true }).catch(() => undefined);
        if (identity && current?.ino === identity.ino && current.dev === identity.dev) {
            await unlink(destination).catch(() => undefined);
        }
        throw new HttpError(500, "The file could not be saved.");
    }
}
