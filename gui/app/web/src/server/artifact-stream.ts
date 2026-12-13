import { createHash } from "node:crypto";
import type { BigIntStats } from "node:fs";
import { constants } from "node:fs";
import { open, realpath } from "node:fs/promises";
import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import { defaultPolicy } from "../../../shared/policy.js";
import { HttpError } from "./errors.js";
import { remoteAccessSuppressedError } from "./request-guard.js";
import { byteRange } from "./viewer-files.js";

const policyLimits = defaultPolicy().limits;

export const artifactPolicy = policyLimits.csp.artifact_sandbox;
const maxArtifactFilenameChars = policyLimits.artifacts.max_filename_chars;

export function artifactFilename(name: string) {
    return Array.from(name.replace(/[\p{C}\\/:*?"<>|]/gu, "_")).slice(-maxArtifactFilenameChars).join("");
}

export function artifactDisposition(action: "inline" | "attachment", name: string) {
    const safe = artifactFilename(name);
    const ascii = safe.replace(/[^ -~]/g, "_");
    return `${action}; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(safe).replace(/['()*]/g,
        (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`)}`;
}

export async function openCheckedArtifact(file: string, identity: BigIntStats) {
    const handle = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK).catch(() => {
        throw new HttpError(409, "The file is no longer available. Refresh and try again.");
    });
    try {
        const info = await handle.stat({ bigint: true });
        if (!info.isFile() || info.dev !== identity.dev || info.ino !== identity.ino || info.size !== identity.size ||
            info.mtimeNs !== identity.mtimeNs || info.ctimeNs !== identity.ctimeNs || await realpath(file).catch(() => "") !== file) {
            throw new HttpError(409, "The file changed. Refresh and try again.");
        }
        return handle;
    } catch (error) {
        await handle.close();
        throw error;
    }
}

export async function streamArtifact(request: IncomingMessage, response: ServerResponse,
    file: string, identity: BigIntStats, contentType: string, view: boolean, name: string,
    isSuppressed?: () => boolean,
) {
    const handle = await openCheckedArtifact(file, identity);
    try {
        if (response.destroyed) return;
        if (isSuppressed?.()) throw remoteAccessSuppressedError();
        const info = identity;
        const size = Number(info.size);
        if (!Number.isSafeInteger(size)) throw new HttpError(413, "This file is too large to serve.");
        const etag = `"${createHash("sha256")
            .update(`${info.dev}:${info.ino}:${info.size}:${info.mtimeNs}:${info.ctimeNs}`).digest("base64url")}"`;
        const range = byteRange(
            request.headers["if-range"] && request.headers["if-range"] !== etag ? undefined : request.headers.range,
            size, request.method === "HEAD", Infinity,
        );
        response.setHeader("accept-ranges", "bytes");
        response.setHeader("cache-control", "no-store");
        response.setHeader("etag", etag);
        if (!range) {
            response.writeHead(416, { "content-range": `bytes */${size}` }).end();
            return;
        }
        const { start, end, partial } = range;
        const length = Math.max(0, end - start + 1);
        if (/^(text\/html|image\/svg\+xml)/.test(contentType)) response.setHeader("content-security-policy", artifactPolicy);
        response.writeHead(partial ? 206 : 200, {
            "content-type": contentType,
            "content-disposition": artifactDisposition(view ? "inline" : "attachment", name || path.basename(file)),
            "content-length": length,
            ...(partial ? { "content-range": `bytes ${start}-${end}/${size}` } : {}),
        });
        if (request.method === "HEAD" || !length) response.end();
        else await pipeline(handle.createReadStream({ start, end, autoClose: false }), response);
    } finally {
        await handle.close();
    }
}
