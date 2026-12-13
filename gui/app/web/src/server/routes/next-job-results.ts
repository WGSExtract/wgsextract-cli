import { createHash, createHmac } from "node:crypto";
import { type BigIntStats } from "node:fs";
import { lstat, realpath, type FileHandle } from "node:fs/promises";
import path from "node:path";
import type { IncomingMessage, ServerResponse } from "node:http";
import { isDatalessReadRefused, openNoRecallRead, OnlineOnlyFileError, type CloudOfflineChecker } from "../cloud-offline.js";
import { errnoCode, HttpError } from "../errors.js";
import { json } from "../http.js";
import { isLocalDesktopRequest, remoteAccessSuppressedError } from "../request-guard.js";
import { revealResultPath } from "../result-paths.js";
import { matchesRecordedMtime, recordedTime } from "../saved-file-mtime.js";
import { usersWorkspaceFor } from "../users-workspace.js";
import { currentJobResult } from "./batch-result-current.js";
import type { RequestHandlerContext } from "./context.js";
import { isRemoteAccessSuppressed } from "./remote-access.js";
import { inlineType } from "../../../../shared/artifact-type.js";
import { defaultPolicy } from "../../../../shared/policy.js";

export type FileRecord = {
    path: string;
    canonical_path?: string;
    fingerprint?: string;
    index?: string;
    artifact?: { retained?: boolean };
    exists?: boolean;
    size_bytes?: number;
    mtime?: string;
    role?: string;
    kind?: string;
    label?: string;
    metrics?: { format?: string; locus?: string };
};
type Result = { inputs?: FileRecord[]; outputs?: FileRecord[]; provenance?: unknown };
export function nextResultRoute(pathname: string, method: string | undefined) {
    const match = /^\/jobs\/([A-Za-z0-9-]+)\/(outputs|provenance|source|current|relatedness)(?:\/([A-Za-z0-9_-]{43})\/(reveal|reuse))?$/.exec(pathname);
    if (!match) return;
    const [, id, action, receipt, mutation] = match;
    if (!id || !action) return;
    if (method === "GET" && !receipt && ["outputs", "provenance", "current", "relatedness"].includes(action)) return { id, action };
    if (method === "POST" && receipt && (
        (action === "outputs" && mutation === "reveal") || (action === "source" && mutation === "reuse")
    )) return { id, action, receipt };
}

export function assertLocalResultRequest(request: IncomingMessage, message = "Job output actions are only available on this computer.") {
    if (!isLocalDesktopRequest(request)) throw new HttpError(403, message);
}

function inside(root: string, file: string) {
    const relative = path.relative(root, file);
    return relative !== "" && relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

export function localAbsolute(file: unknown): file is string {
    return typeof file === "string" && path.isAbsolute(file) && !file.includes("\0") &&
        !/^[/\\]{2}/.test(file) && (process.platform !== "win32" || /^[A-Za-z]:[\\/]/.test(file));
}

export function receiptFor(context: RequestHandlerContext, job: string, output: FileRecord, kind: "output" | "source" = "output") {
    return createHmac("sha256", context.apiToken)
        .update(JSON.stringify([kind, job, output.path, output.canonical_path, output.exists, output.mtime, output.size_bytes]))
        .digest("base64url");
}

type FileCheck = { state: "available"; resolved: string; identity: BigIntStats } |
    { state: "denied" | "changed" | "missing" | "not_saved" };

export async function checkFile(output: FileRecord, roots: string[], requireIdentity = false): Promise<FileCheck> {
    const file = output.path;
    // Older receipts can reveal an unchanged canonical path, never a new symlink target.
    const expected = output.canonical_path ?? file;
    if (!localAbsolute(file) || !localAbsolute(expected) || !roots.some((root) => inside(root, expected))) {
        return { state: "denied" };
    }
    if (output.exists === false || output.artifact?.retained === false) return { state: "not_saved" };
    const savedTime = recordedTime(output.mtime);
    const hasSize = typeof output.size_bytes === "number" && Number.isSafeInteger(output.size_bytes);
    if (requireIdentity && (output.exists !== true || !hasSize || savedTime === undefined)) return { state: "denied" };
    try {
        const resolved = await realpath(file);
        if (path.relative(expected, resolved) !== "" || !roots.some((root) => inside(root, resolved))) {
            return { state: "denied" };
        }
        const info = await lstat(resolved, { bigint: true });
        if (!info.isFile()) return { state: "denied" };
        if ((hasSize && output.size_bytes !== Number(info.size)) || !matchesRecordedMtime(info.mtimeNs, savedTime)) {
            return { state: "changed" };
        }
        return { state: "available", resolved, identity: info };
    } catch (error) {
        return { state: ["ENOENT", "ENOTDIR"].includes(errnoCode(error) ?? "") ? "missing" : "denied" };
    }
}

const maxRelatednessTableBytes = defaultPolicy().limits.queries.max_relatedness_table_bytes;

async function relatednessTable(
    outputs: FileRecord[],
    role: string,
    roots: string[],
    signal: AbortSignal,
    checkOnlineOnly?: CloudOfflineChecker,
) {
    const record = outputs.find((file) => file.role === role && /\.tsv$/i.test(file.path));
    const size = record?.size_bytes;
    if (!record || size === undefined || size <= 0 || size > maxRelatednessTableBytes) return;
    const file = await checkFile(record, roots, true);
    if (file.state !== "available") return;
    signal.throwIfAborted();
    const onlineOnlyError = () =>
        new HttpError(409, `Make ${path.basename(file.resolved)} available on this device first.`);
    let handle: FileHandle;
    try {
        ({ handle } = await openNoRecallRead(file.resolved, { signal, checkOnlineOnly }));
    } catch (error) {
        if (error instanceof OnlineOnlyFileError || isDatalessReadRefused(error)) {
            throw onlineOnlyError();
        }
        if (signal.aborted) throw error;
        return;
    }
    try {
        const before = await handle.stat({ bigint: true });
        if (!before.isFile() || before.dev !== file.identity.dev || before.ino !== file.identity.ino ||
            before.size !== BigInt(size) || !matchesRecordedMtime(before.mtimeNs, recordedTime(record.mtime))) return;
        const bytes = Buffer.alloc(size);
        let offset = 0;
        while (offset < size) {
            signal.throwIfAborted();
            const { bytesRead } = await handle.read(bytes, offset, size - offset, offset);
            if (!bytesRead) return;
            offset += bytesRead;
        }
        const after = await handle.stat({ bigint: true });
        if (before.ctimeNs === after.ctimeNs && before.size === after.size) return bytes.toString("utf8");
    } catch (error) {
        if (error instanceof OnlineOnlyFileError || isDatalessReadRefused(error)) {
            throw onlineOnlyError();
        }
        throw error;
    } finally {
        await handle.close();
    }
}

export async function serveNextJobResult(
    route: NonNullable<ReturnType<typeof nextResultRoute>>, response: ServerResponse,
    context: RequestHandlerContext, read: (suffix: string) => Promise<Response>, signal: AbortSignal, local: boolean,
) {
    const { id, action, receipt } = route;
    const snapshot = await read(`/jobs/${id}${action === "provenance" || action === "current" ? "?full=1" : ""}`);
    if (!snapshot.ok) {
        await snapshot.body?.cancel();
        if (snapshot.status === 404) throw new HttpError(404, "This job receipt is no longer available.");
        throw new HttpError(502, "Could not read the saved job receipt.");
    }
    const job = await snapshot.json() as {
        id?: string; op?: string; status?: string; started?: string; finished?: string;
        result?: Result; params?: Record<string, unknown>;
    };
    if (job.id !== id || !job.result) throw new HttpError(404, "No result was saved for this job.");
    if (action === "provenance") {
        return json(response, { provenance: job.result.provenance ?? null });
    }
    if (job.status === "running" || job.status === "queued") {
        throw new HttpError(409, "This job is still running.");
    }
    if (action === "relatedness" && (job.op !== "ancestry/relate" || job.status !== "succeeded")) {
        throw new HttpError(404, "This job has no saved relatedness result.");
    }
    const outputs = job.result.outputs ?? [];
    const inputs = local && job.op === "microarray" ? job.result.inputs?.filter(({ role }) => role === "input") ?? [] : [];
    const input = inputs.length === 1 ? inputs[0] : undefined;
    const target = action === "source" ? input : receipt && outputs.find((output) =>
        localAbsolute(output.path) && receiptFor(context, id, output) === receipt);
    if (receipt && (!target || (action === "source" && receiptFor(context, id, target, "source") !== receipt))) {
        throw new HttpError(409, "This file receipt is stale. Refresh the result.");
    }
    const discovery = await read("");
    if (!discovery.ok) {
        await discovery.body?.cancel();
        throw new HttpError(502, "Could not check the job server's allowed folders.");
    }
    const { allowed_paths: allowed } = await discovery.json() as { allowed_paths?: unknown };
    if (!Array.isArray(allowed)) throw new HttpError(502, "The job server did not report its allowed folders.");
    // Discovery supplies the CLI's canonical roots. Re-resolving a replaced root would widen its scope.
    const roots = allowed.filter(localAbsolute);
    if (action === "relatedness") {
        const [pairs, samples] = await Promise.all(
            ["relate_pairs", "relate_samples"].map((role) =>
                relatednessTable(outputs, role, roots, signal, context.isOnlineOnlyPath)),
        );
        if (!local && isRemoteAccessSuppressed(context)) throw remoteAccessSuppressedError();
        return json(response, { pairs, samples });
    }
    if (action === "current") {
        // Implicit scientific defaults come from this config. Do not equate older settings with today's defaults.
        const config = await lstat(path.join(usersWorkspaceFor(context.bundleRoot), "config.toml")).catch(() => undefined);
        const unchanged = !!config?.isFile() && Math.max(config.mtimeMs, config.ctimeMs) <= Date.parse(job.started ?? "");
        return json(response, {
            op: job.op, params: job.params ?? {}, current: unchanged && await currentJobResult(job, roots, signal),
        });
    }
    if (target) {
        const checked = await checkFile(target, roots, action === "source");
        const { state } = checked;
        if (state === "missing") throw new HttpError(404, "This file was moved or deleted.");
        if (state === "not_saved") throw new HttpError(404, "This job did not save this file.");
        if (state === "changed") throw new HttpError(409, "This file changed since the job ran.");
        if (state !== "available") throw new HttpError(403, "This file is not available in the allowed folders.");
        signal.throwIfAborted();
        if (action === "source") return json(response, { path: checked.resolved });
        await revealResultPath(checked.resolved, context.bundleRoot, context.launchExternalProcess);
        return json(response, { ok: true });
    }
    const files = [];
    const folders = [];
    for (const [outputIndex, output] of outputs.entries()) {
        if (!localAbsolute(output.path)) continue;
        signal.throwIfAborted();
        const checked = await checkFile(output, roots);
        if (checked.state === "available") folders.push(path.dirname(checked.resolved));
        files.push({
            receipt: receiptFor(context, id, output), outputIndex, name: path.basename(output.path), state: checked.state,
            size_bytes: checked.state === "available" ? Number(checked.identity.size) : output.size_bytes,
            viewable: checked.state === "available" && !!inlineType(output.path, Number(checked.identity.size)),
            role: output.role, kind: output.kind, label: output.label, format: output.metrics?.format,
        });
    }
    const folder = folders[0];
    const folderReceipt = local && folder && folders.length === outputs.length &&
        folders.every((candidate) => path.relative(folder, candidate) === "")
        ? files[0]?.receipt
        : undefined;
    const source = input ? await checkFile(input, roots, true) : undefined;
    const verifiedSource = input && source?.state === "available" ? {
        // Match the CLI Library file ID without returning its canonical path.
        id: createHash("sha256").update(source.resolved).digest("hex"),
        name: path.basename(source.resolved),
        receipt: receiptFor(context, id, input, "source"),
    } : undefined;
    if (!local && isRemoteAccessSuppressed(context)) throw remoteAccessSuppressedError();
    return json(response, { files, folderReceipt, source: verifiedSource });
}
