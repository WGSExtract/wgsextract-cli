import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { lstat, open } from "node:fs/promises";
import { matchesRecordedMtime, recordedTime } from "../saved-file-mtime.js";
import { checkFile, type FileRecord } from "./next-job-results.js";

type Snapshot = {
    status?: string;
    finished?: string;
    params?: Record<string, unknown>;
    result?: { inputs?: FileRecord[]; outputs?: FileRecord[]; provenance?: unknown };
};

async function matches(record: FileRecord, roots: string[], finished: number, signal: AbortSignal, reference = false) {
    if (!/^wgse-fp1:[a-f0-9]{64}$/.test(record.fingerprint ?? "")) return false;
    const file = await checkFile(record, roots, !reference);
    if (file.state !== "available") return false;
    if (record.index) {
        // The manifest records the index path, but not a fingerprint for this sidecar.
        const index = await checkFile({ path: record.index }, roots);
        if (index.state !== "available" || (await lstat(index.resolved)).mtimeMs > finished) return false;
    }
    const stream = await open(file.resolved, constants.O_RDONLY | constants.O_NONBLOCK | (constants.O_NOFOLLOW ?? 0));
    try {
        const stats = await stream.stat({ bigint: true });
        const size = Number(stats.size);
        if (!stats.isFile() || !Number.isSafeInteger(size) ||
            (!reference && (size !== record.size_bytes || !matchesRecordedMtime(stats.mtimeNs, recordedTime(record.mtime))))) return false;
        // Match the CLI's bounded wgse-fp1 format; never read whole genomes.
        const block = 1024 * 1024;
        const length = size <= 3 * block ? size : block;
        const buffer = Buffer.alloc(length);
        const digest = createHash("sha256").update(`wgse-fp1\0${size}\0`);
        const offsets = size <= 3 * block ? [0] : [0, Math.floor((size - block) / 2), size - block];
        for (const offset of offsets) {
            signal.throwIfAborted();
            if ((await stream.read(buffer, 0, length, offset)).bytesRead !== length) return false;
            digest.update(buffer);
        }
        const after = await stream.stat({ bigint: true });
        return stats.ctimeNs === after.ctimeNs && stats.size === after.size
            && `wgse-fp1:${digest.digest("hex")}` === record.fingerprint;
    } finally { await stream.close(); }
}

export async function currentJobResult({ status, finished, params, result }: Snapshot, roots: string[], signal: AbortSignal) {
    const time = Date.parse(finished ?? "");
    const input = params?.input;
    if (status !== "succeeded" || !Number.isFinite(time) || typeof input !== "string"
        || !Array.isArray(result?.inputs) || !Array.isArray(result.outputs)
        || !result.inputs.some(({ path, canonical_path }) => input === path || input === canonical_path)) return false;
    const files = [...result.inputs, ...result.outputs.filter((file) => file.artifact?.retained !== false)];
    try {
        const provenance = result.provenance;
        const reference = provenance && typeof provenance === "object" && "reference" in provenance ? provenance.reference : null;
        if (reference == null && typeof params?.ref === "string" && params.ref) return false;
        if (reference != null) {
            if (typeof reference !== "object" || !("path" in reference) || typeof reference.path !== "string" ||
                !("fingerprint" in reference) || typeof reference.fingerprint !== "string" ||
                !await matches({ path: reference.path, fingerprint: reference.fingerprint }, roots, time, signal, true)) return false;
        }
        for (const file of files) {
            if (!await matches(file, roots, time, signal)) return false;
        }
        return true;
    } catch { return false; }
}
