import { randomUUID } from "node:crypto";
import type { ServerResponse } from "node:http";
import type { NetworkMode } from "../../../../shared/network-settings.js";
import { defaultPolicy } from "../../../../shared/policy.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { openJobServerResponse, type JobServerAddress } from "../job-server-client.js";
import { withCurrentNetworkMode } from "../network-settings.js";

const rerunLimits = defaultPolicy().limits.jobs;
export const jobRerunRoute = /^\/v1\/jobs\/[A-Za-z0-9-]+\/rerun$/;
type Approval = { path: string; plan: string; mode: NetworkMode; expires: number; review: boolean };
const approvals = new WeakMap<JobServerAddress, Map<string, Approval>>();
const approvalLifetimeMs = rerunLimits.rerun_approval_lifetime_seconds * 1000;
const maxRerunApprovals = rerunLimits.max_rerun_approvals;
const maxRerunPlanBytes = rerunLimits.max_rerun_plan_bytes;

export async function guardedRerun(
    address: JobServerAddress, path: string, input: Record<string, unknown>, response: ServerResponse, signal: AbortSignal,
    dispatch: (target: string) => Promise<void>,
) {
    const { resume, approval, review = false, allowOnlineOnly = false, onlineOnlyDigest } = input;
    if (Object.keys(input).some((key) => !["resume", "approval", "review", "allowOnlineOnly", "onlineOnlyDigest"].includes(key)) ||
        typeof resume !== "boolean" ||
        typeof review !== "boolean" || typeof allowOnlineOnly !== "boolean" || (review && resume) ||
        // The digest from the 409 file_online_only: the CLI approves only an unchanged list.
        (onlineOnlyDigest !== undefined && (!allowOnlineOnly || typeof onlineOnlyDigest !== "string" ||
            !/^[a-f0-9]{64}$/.test(onlineOnlyDigest))) ||
        (approval !== undefined && (typeof approval !== "string" || (!resume && !review)))) {
        throw new HttpError(400, "Invalid job rerun request.", "usage");
    }
    if (!address.offlineJobRerun) throw new HttpError(503, "Reruns need a newer CLI.", "job_rerun_unsupported");
    let pending = approvals.get(address);
    if (!pending) approvals.set(address, pending = new Map());
    const approved = typeof approval === "string" ? pending.get(approval) : undefined;
    if (typeof approval === "string") pending.delete(approval);
    const onlineOnly = allowOnlineOnly
        ? `&allow_online_only=1${typeof onlineOnlyDigest === "string" ? `&online_only_digest=${onlineOnlyDigest}` : ""}`
        : "";
    const offline = `${path}?offline=1${resume ? "&resume=1" : ""}${onlineOnly}`;
    if (!address.guardedJobRerun && approval === undefined && !review) return dispatch(offline);
    const reviewQuery = new URLSearchParams(review ? { download: "1" } : {});
    if (resume && allowOnlineOnly) {
        reviewQuery.set("allow_online_only", "1");
        if (typeof onlineOnlyDigest === "string") reviewQuery.set("online_only_digest", onlineOnlyDigest);
    }
    const plan = await readPlan(address, reviewQuery.size ? `${path}?${reviewQuery}` : path, signal);
    if (plan.kind === "online-only" && resume) return json(response, plan.disclosure, 409);
    if ((plan.kind === "offline" || plan.kind === "online-only") && approval === undefined && !review) {
        // POST rechecks the current list, returning its disclosure or accepting the digest.
        return dispatch(offline);
    }
    if (plan.kind !== "public-download" || (!resume && !review)) {
        throw new HttpError(409, "Open the original tool to review this job.", "job_rerun_original_tool");
    }
    await withCurrentNetworkMode(async (mode) => {
        signal.throwIfAborted();
        if (mode === "off") return reply(response, plan, "blocked");
        if (approved?.path === path && approved.plan === plan.plan &&
            approved.mode === mode && approved.review === review && approved.expires > Date.now()) {
            const query = new URLSearchParams({
                ...(resume ? { resume: "1" } : {}), download: "1", network: mode, plan: plan.plan,
                ...(mode === "low" ? { allow_large_download: "1" } : {}),
                ...(allowOnlineOnly ? { allow_online_only: "1" } : {}),
                ...(typeof onlineOnlyDigest === "string" ? { online_only_digest: onlineOnlyDigest } : {}),
            });
            return dispatch(`${path}?${query}`);
        }
        const ticket = randomUUID();
        if (pending.size >= maxRerunApprovals) {
            const oldest = pending.keys().next().value;
            if (oldest) pending.delete(oldest);
        }
        pending.set(ticket, { path, plan: plan.plan, mode, review, expires: Date.now() + approvalLifetimeMs });
        return reply(response, plan, mode, ticket);
    });
}

type Plan = { kind: "offline" } | { kind: "online-only"; disclosure: object } | {
    kind: "public-download"; plan: string; origins: string[]; files: string[]; folders: string[];
    downloadBytes: number | null; licences?: string[];
};

function reply(response: ServerResponse, plan: Extract<Plan, { kind: "public-download" }>,
    mode: "blocked" | "low" | "full", approval?: string,
) {
    const blocked = mode === "blocked";
    json(response, {
        error: {
            code: blocked ? "job_network_blocked" : "job_network_consent_required",
            message: blocked ? "Current network settings do not allow this transfer." : "Review the public download before continuing.",
        },
        consent: {
            mode, approval, origins: plan.origins, files: plan.files, folders: plan.folders,
            downloadBytes: plan.downloadBytes,
            ...(plan.licences?.length ? { licences: plan.licences } : {}),
        },
    }, blocked ? 403 : 409);
}

async function readPlan(address: JobServerAddress, path: string, signal: AbortSignal): Promise<Plan> {
    const upstream = await openJobServerResponse(address, "GET", path, {}, undefined, signal)
        .catch(() => { throw badPlan(); });
    try {
        const chunks: Buffer[] = [];
        let length = 0;
        for await (const chunk of upstream) {
            if (!Buffer.isBuffer(chunk) || (length += chunk.length) > maxRerunPlanBytes) throw badPlan();
            chunks.push(chunk);
        }
        const plan: unknown = JSON.parse(Buffer.concat(chunks).toString("utf8"));
        if (upstream.statusCode !== 200) {
            if (upstream.statusCode === 404) throw new HttpError(404, "Job not found.", "unknown_job");
            if (upstream.statusCode === 409 && plan && typeof plan === "object" && "error" in plan &&
                plan.error && typeof plan.error === "object" && "code" in plan.error &&
                (plan.error.code === "file_online_only" || plan.error.code === "reference_unconfirmed")) {
                return { kind: "online-only", disclosure: plan };
            }
            if (upstream.statusCode === 403 || upstream.statusCode === 409) {
                throw new HttpError(upstream.statusCode, "Open the original tool to review this job.", "job_rerun_original_tool");
            }
            throw badPlan();
        }
        if (plan && typeof plan === "object" && "kind" in plan) {
            if (plan.kind === "offline") return { kind: "offline" };
            if (plan.kind === "public-download" && "plan" in plan && typeof plan.plan === "string" &&
                /^[a-f0-9]{64}$/.test(plan.plan) && "origins" in plan && list(plan.origins) &&
                "files" in plan && list(plan.files) && "folders" in plan && list(plan.folders)) {
                const bytes = "download_bytes" in plan && typeof plan.download_bytes === "number" && plan.download_bytes > 0
                    ? plan.download_bytes : null;
                const licences = "licences" in plan && list(plan.licences) ? plan.licences : undefined;
                return {
                    kind: plan.kind, plan: plan.plan, origins: plan.origins, files: plan.files, folders: plan.folders,
                    downloadBytes: bytes, ...(licences ? { licences } : {}),
                };
            }
        }
        throw badPlan();
    } catch (error) {
        if (error instanceof HttpError) throw error;
        throw badPlan();
    } finally {
        upstream.destroy();
    }
}

function list(value: unknown): value is string[] {
    return Array.isArray(value) && value.length > 0 && value.every((part) => typeof part === "string");
}

function badPlan() {
    return new HttpError(502, "Could not read the rerun plan from the local CLI.", "job_rerun_unavailable");
}
