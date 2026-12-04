import { createHmac } from "node:crypto";
import { realpath, stat } from "node:fs/promises";
import path from "node:path";
import type { IncomingMessage, ServerResponse } from "node:http";
import { errnoCode, HttpError } from "../errors.js";
import { json } from "../http.js";
import { isNumericLoopback } from "../local-job-server-url.js";
import { hasLoopbackRequestHost } from "../request-guard.js";
import { revealResultPath } from "../result-paths.js";
import type { RequestHandlerContext } from "./context.js";

type Output = {
    path: string;
    exists?: boolean;
    size_bytes?: number;
    mtime?: string;
    role?: string;
    kind?: string;
    label?: string;
    metrics?: { format?: string };
};
type Result = { outputs?: Output[]; provenance?: unknown };
type Action = "outputs" | "provenance";

export function nextResultRoute(pathname: string, method: string | undefined) {
    const match = /^\/jobs\/([A-Za-z0-9-]+)\/(outputs|provenance)(?:\/([A-Za-z0-9_-]{43})\/reveal)?$/.exec(pathname);
    if (!match) return;
    const [, id, action, receipt] = match;
    if (!id) return;
    if (receipt ? method !== "POST" || action !== "outputs" : method !== "GET") return;
    return { id, action: action as Action, receipt };
}

export function assertLocalResultRequest(request: IncomingMessage) {
    const local = (address?: string) => isNumericLoopback(address?.replace(/^::ffff:/i, "") ?? "");
    if (!hasLoopbackRequestHost(request) || !local(request.socket.remoteAddress) || !local(request.socket.localAddress)) {
        throw new HttpError(403, "Job output actions are only available on this computer.");
    }
}

function inside(root: string, file: string) {
    const relative = path.relative(root, file);
    return relative !== "" && relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

function receiptFor(context: RequestHandlerContext, job: string, output: Output) {
    return createHmac("sha256", context.apiToken)
        .update(JSON.stringify([job, output.path, output.exists, output.mtime, output.size_bytes]))
        .digest("base64url");
}

async function outputState(output: Output, roots: string[]) {
    const file = output.path;
    if (!roots.some((root) => inside(root, file))) return "denied";
    if (output.exists === false) return "not_saved";
    try {
        const resolved = await realpath(file);
        // Never follow a saved output that now resolves to a different file.
        if (path.relative(file, resolved) !== "") return "denied";
        const info = await stat(resolved);
        if (!info.isFile()) return "denied";
        const savedTime = output.mtime ? Date.parse(output.mtime) : NaN;
        if ((typeof output.size_bytes === "number" && output.size_bytes !== info.size)
            || (Number.isFinite(savedTime) && Math.abs(savedTime - info.mtimeMs) >= 2)) return "changed";
        return "available";
    } catch (error) {
        return ["ENOENT", "ENOTDIR"].includes(errnoCode(error) ?? "") ? "missing" : "denied";
    }
}

export async function serveNextJobResult(
    route: NonNullable<ReturnType<typeof nextResultRoute>>, response: ServerResponse,
    context: RequestHandlerContext, read: (suffix: string) => Promise<Response>, signal: AbortSignal,
) {
    const { id, action, receipt } = route;
    const snapshot = await read(`/jobs/${id}${action === "provenance" ? "?full=1" : ""}`);
    if (!snapshot.ok) {
        await snapshot.body?.cancel();
        if (snapshot.status === 404) throw new HttpError(404, "This job receipt is no longer available.");
        throw new HttpError(502, "Could not read the saved job receipt.");
    }
    const job = await snapshot.json() as { id?: string; status?: string; result?: Result };
    if (job.id !== id || !job.result) throw new HttpError(404, "No result was saved for this job.");
    if (action === "provenance") {
        return json(response, { provenance: job.result.provenance ?? null });
    }
    if (job.status === "running" || job.status === "queued") {
        throw new HttpError(409, "This job is still running.");
    }
    const outputs = (job.result.outputs ?? []).filter(({ path: file }) =>
        typeof file === "string" && path.isAbsolute(file) && !file.includes("\0") &&
        (process.platform !== "win32" || /^[A-Za-z]:[\\/]/.test(file)));
    const target = receipt && outputs.find((output) => receiptFor(context, id, output) === receipt);
    if (receipt && !target) throw new HttpError(409, "This output receipt is stale. Refresh the result.");
    const discovery = await read("");
    if (!discovery.ok) {
        await discovery.body?.cancel();
        throw new HttpError(502, "Could not check the job server's allowed folders.");
    }
    const { allowed_paths: allowed } = await discovery.json() as { allowed_paths?: unknown };
    if (!Array.isArray(allowed)) throw new HttpError(502, "The job server did not report its allowed folders.");
    const roots = allowed.filter((root): root is string => typeof root === "string" && path.isAbsolute(root));
    if (target) {
        const state = await outputState(target, roots);
        if (state === "missing") throw new HttpError(404, "This file was moved or deleted.");
        if (state === "not_saved") throw new HttpError(404, "This job did not save this file.");
        if (state === "changed") throw new HttpError(409, "This file changed since the job ran.");
        if (state !== "available") throw new HttpError(403, "This file cannot be revealed.");
        signal.throwIfAborted();
        await revealResultPath(target.path, context.runProcess, context.bundleRoot);
        return json(response, { ok: true });
    }
    const files = [];
    for (const output of outputs) {
        signal.throwIfAborted();
        files.push({
            receipt: receiptFor(context, id, output), name: path.basename(output.path), state: await outputState(output, roots),
            size_bytes: output.size_bytes, role: output.role, kind: output.kind, label: output.label, format: output.metrics?.format,
        });
    }
    return json(response, { files });
}
