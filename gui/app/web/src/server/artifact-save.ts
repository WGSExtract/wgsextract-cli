import { randomBytes } from "node:crypto";
import { constants, type BigIntStats } from "node:fs";
import { link, lstat, open, realpath, rename, unlink } from "node:fs/promises";
import path from "node:path";
import type { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { errnoCode, HttpError, isErrnoCode } from "./errors.js";

let browserPublication = Promise.resolve();

// Serialize the final checks and publish, not the potentially long copies.
async function publishBrowserArtifact(publish: () => Promise<void>) {
    const next = browserPublication.then(publish);
    browserPublication = next.catch(() => undefined);
    await next;
}

/**
 * Native dialogs already confirm replacement. Browser Save As only creates a
 * new file in the checked folder, and publishes it after the copy completes.
 */
export async function saveArtifact(
    destination: string, source: Readable, signal: AbortSignal, browser = false,
    { beforeOpen, publishLink = link }: { beforeOpen?: () => Promise<void>; publishLink?: typeof link } = {},
) {
    const folder = path.dirname(destination);
    const checkFolder = async () => {
        if (!browser) return;
        const canonical = await realpath(folder).catch(() => undefined);
        if (!canonical || path.relative(folder, canonical) !== "") throw destinationChanged();
    };
    await checkFolder();
    await refuseUnsafeDestination(destination, browser);
    const partial = path.join(folder, `.${path.basename(destination)}.${randomBytes(6).toString("hex")}.partial`);
    const flags = constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | (browser ? constants.O_NOFOLLOW ?? 0 : 0);
    await beforeOpen?.();
    const output = await open(partial, flags, 0o600).catch(() => {
        throw new HttpError(400, "The selected file could not be created.");
    });
    let identity: BigIntStats | undefined;
    const isOwnPartial = async () => {
        const entry = await lstat(partial, { bigint: true }).catch(() => undefined);
        return identity && entry?.isFile() && entry.dev === identity.dev && entry.ino === identity.ino;
    };
    const checkPartial = async () => {
        identity = await output.stat({ bigint: true });
        await checkFolder();
        if (!(await isOwnPartial())) throw destinationChanged();
    };
    try {
        // Browser/remote requests cannot rewrite filesystem paths. These checks catch ordinary
        // directory changes, not races orchestrated by a local process with write access.
        if (browser) await checkPartial();
        const writer = output.createWriteStream({ autoClose: !browser });
        try {
            await pipeline(source, writer, { signal });
            if (browser) {
                await publishBrowserArtifact(async () => {
                    signal.throwIfAborted();
                    await checkPartial();
                    try {
                        await publishLink(partial, destination);
                    } catch (error) {
                        if (isErrnoCode(error, "EEXIST")) throw destinationConflict();
                        if (!isErrnoCode(error, "EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS")) throw error;
                        // FAT32/exFAT cannot link. Same-directory rename publishes the complete file;
                        // a separate local writer racing the absence check is outside our threat model.
                        await checkPartial();
                        await refuseUnsafeDestination(destination, true);
                        await rename(partial, destination);
                    }
                });
            } else {
                await refuseUnsafeDestination(destination, false);
                await rename(partial, destination);
            }
        } finally {
            writer.destroy();
        }
    } catch (error) {
        if (!browser) await unlink(partial).catch(() => undefined);
        if (error instanceof HttpError) throw error;
        throw new HttpError(500, "The file could not be saved.");
    } finally {
        await output.close();
        if (browser && await isOwnPartial()) await unlink(partial).catch(() => undefined);
    }
}

function destinationChanged() {
    return new HttpError(403, "This destination changed or is no longer available in the allowed folders.");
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
