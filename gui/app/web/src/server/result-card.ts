import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { open } from "node:fs/promises";
import path from "node:path";
import type { SavedResultCard } from "../../../shared/job-history.js";
import { defaultPolicy } from "../../../shared/policy.js";
import type { ResultFile } from "../../../shared/result-document.js";
import { errnoCode, HttpError } from "./errors.js";
import type { ResultPaths } from "./result-paths.js";

/** The name `wgsextract --card` gives a result card (docs/result-manifest.md). */
export const resultCardSuffix = ".card.html";
/** Cards are a few kilobytes; a command that printed a very long report still fits. */
const maximumCardBytes = defaultPolicy().limits.queries.max_result_card_bytes;

export interface ResultCard {
    path: string;
    name: string;
    html: string;
}

/**
 * Reads a result card the page may show: a `.card.html` file listed in a result document this server read.
 * The page shows it in a sandboxed frame without scripts, so the HTML is returned as text.
 */
export async function readResultCard(filePath: string, paths: ResultPaths, cwd: string): Promise<ResultCard> {
    const absolutePath = path.resolve(cwd, filePath);
    if (!absolutePath.endsWith(resultCardSuffix) || !paths.has(absolutePath)) {
        throw new HttpError(403, "Only result cards listed in an action's result can be shown.");
    }
    return resultCard(absolutePath, await readCardContents(absolutePath));
}

/** Call only with a card listed by the server's parsed result, never a request-supplied path. */
export async function savedResultCard(file: ResultFile, cwd: string): Promise<SavedResultCard | undefined> {
    const absolutePath = path.resolve(cwd, file.path);
    if (!absolutePath.endsWith(resultCardSuffix) || !file.fingerprint?.startsWith("wgse-fp1:")) return;
    const contents = await readCardContents(absolutePath).catch(() => undefined);
    // A competing run may have published to this path before the GUI received the original result.
    if (contents && file.fingerprint === wholeCardFingerprint(contents)) {
        return { path: absolutePath, sha256: cardDigest(contents) };
    }
}

/** Refuse an overwritten card rather than showing the results of a different run. */
export async function readSavedResultCard(card: SavedResultCard): Promise<ResultCard> {
    if (card.path.endsWith(resultCardSuffix)) {
        const contents = await readCardContents(card.path);
        if (cardDigest(contents) === card.sha256) return resultCard(card.path, contents);
    }
    throw new HttpError(404, "Saved result card is unavailable.");
}

function cardDigest(contents: Buffer): string {
    return createHash("sha256").update(contents).digest("hex");
}

function wholeCardFingerprint(contents: Buffer): string | undefined {
    const size = contents.byteLength;
    // The CLI's wgse-fp1 samples files above 3 MiB. A sampled fingerprint cannot verify a run's complete card.
    if (size > 3 * 1024 * 1024) return;
    const digest = createHash("sha256").update(`wgse-fp1\0${size}\0`).update(contents);
    return `wgse-fp1:${digest.digest("hex")}`;
}

function resultCard(absolutePath: string, contents: Buffer): ResultCard {
    return { path: absolutePath, name: path.basename(absolutePath), html: contents.toString("utf8") };
}

async function readCardContents(absolutePath: string): Promise<Buffer> {
    let handle;
    try {
        handle = await open(absolutePath, constants.O_RDONLY | (constants.O_NONBLOCK ?? 0));
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT" || errnoCode(error) === "ENOTDIR") {
            throw new HttpError(404, `File not found: ${absolutePath}`);
        }
        throw error;
    }
    try {
        const info = await handle.stat();
        if (!info.isFile()) {
            throw new HttpError(404, `File not found: ${absolutePath}`);
        }
        if (info.size > maximumCardBytes) {
            throw new HttpError(413, `The result card is too large to show: ${absolutePath}`);
        }
        return await handle.readFile();
    }
    finally {
        await handle.close();
    }
}
