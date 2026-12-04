import { randomUUID } from "node:crypto";
import type { LooseRecord } from "../../../../shared/types.js";
import type { NetworkMode } from "../../../../shared/network-settings.js";
import { HttpError } from "../errors.js";
import { getJob, publicDownload, type JobServerAddress } from "../job-server-client.js";
import { withCurrentNetworkMode } from "../network-settings.js";

type Approval = { kind: string; id: string; plan: string; mode: NetworkMode; expires: number };
const approvals = new WeakMap<JobServerAddress, Map<string, Approval>>();

export async function reviewReferenceDownload(address: JobServerAddress, body: LooseRecord) {
    const { kind, id, approval } = body;
    if (Object.keys(body).some((key) => !["kind", "id", "approval"].includes(key)) ||
        (kind !== "reference" && kind !== "example") || typeof id !== "string" ||
        !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/.test(id) ||
        (approval !== undefined && typeof approval !== "string")) {
        throw new HttpError(400, "Select a catalog reference or public example.", "usage");
    }
    if (!address.guardedPublicDownload) throw new HttpError(503, "Downloads need a newer CLI.");
    let pending = approvals.get(address);
    if (!pending) approvals.set(address, pending = new Map());
    const tickets = pending;
    const approved = typeof approval === "string" ? pending.get(approval) : undefined;
    if (typeof approval === "string") pending.delete(approval);
    const selector = { kind, id };
    const { kind: planKind, plan, origins, files, folders, download_bytes } = await publicDownload(address, selector);
    if (planKind !== "public-download" || typeof plan !== "string" || !/^[a-f0-9]{64}$/.test(plan) ||
        !textList(origins) || !textList(files) || !textList(folders)) {
        throw new HttpError(502, "Could not read the public download plan.");
    }
    const disclosure = {
        origins, files, folders,
        downloadBytes: typeof download_bytes === "number" && download_bytes > 0 ? download_bytes : null,
    };
    return withCurrentNetworkMode(async (mode) => {
        if (mode === "off") return { consent: { ...disclosure, mode: "blocked" } };
        if (typeof approval === "string" && approved?.kind === kind && approved.id === id &&
            approved.plan === plan && approved.mode === mode && approved.expires > Date.now()) {
            try {
                const job = await publicDownload(address, {
                    ...selector, plan, network: mode, allow_large_download: mode === "low",
                }, approval);
                if (job.id === approval) return { job: { id: approval } };
            } catch (error) {
                if (error instanceof HttpError && error.status < 500 && error.code !== "job_id_in_use") throw error;
            }
            const job = await getJob(address, approval, AbortSignal.timeout(3_000)).catch(() => undefined);
            return job ? { job: { id: approval } } : { uncertain: true };
        }
        const ticket = randomUUID();
        if (tickets.size >= 64) {
            const oldest = tickets.keys().next().value;
            if (oldest) tickets.delete(oldest);
        }
        tickets.set(ticket, { kind, id, plan, mode, expires: Date.now() + 5 * 60_000 });
        return { consent: { ...disclosure, mode, approval: ticket } };
    });
}

function textList(value: unknown): value is string[] {
    return Array.isArray(value) && value.length > 0 && value.every((part) => typeof part === "string");
}
