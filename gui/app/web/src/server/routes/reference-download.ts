import { randomUUID } from "node:crypto";
import path from "node:path";
import type { LooseRecord } from "../../../../shared/types.js";
import type { NetworkMode } from "../../../../shared/network-settings.js";
import { HttpError } from "../errors.js";
import { getJob, publicDownload, startJob, type JobServerAddress } from "../job-server-client.js";
import { withCurrentNetworkMode } from "../network-settings.js";

type Approval = { kind: string; id: string; plan: string; mode: NetworkMode; expires: number };
const approvals = new WeakMap<JobServerAddress, Map<string, Approval>>();

const analysisOpPattern = /^[a-z0-9-]+(?:\/[a-z0-9-]+)*$/;
const standardIdPattern = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/;
const ancestryLicence = ["gnomAD v3.1 HGDP+1KG (Koenig et al. 2024, Genome Research; CC0 1.0)"];

export async function reviewReferenceDownload(
    address: JobServerAddress, body: LooseRecord, ancestry?: { file: string; installed: boolean }, origin?: string,
) {
    const { kind, id, approval, options } = body;
    const isAnalysis = kind === "analysis";
    const validId = typeof id === "string" && (isAnalysis ? analysisOpPattern.test(id) : standardIdPattern.test(id));
    const validOptions = isAnalysis
        ? !!options && typeof options === "object" && !Array.isArray(options)
        : options === undefined || (kind !== "ancestry" && !!options && typeof options === "object" && !Array.isArray(options));
    if (Object.keys(body).some((key) => !["kind", "id", "approval", "options"].includes(key)) ||
        typeof kind !== "string" ||
        !["reference", "example", "example-tag", "example-all", "resource", "ancestry", "analysis"].includes(kind) ||
        !validId || !validOptions ||
        (approval !== undefined && typeof approval !== "string")) {
        throw new HttpError(400, "Select a catalog reference or public example.", "usage");
    }
    if (!address.guardedPublicDownload) throw new HttpError(503, "Downloads need a newer CLI.");
    let pending = approvals.get(address);
    if (!pending) approvals.set(address, pending = new Map());
    const tickets = pending;
    const approved = typeof approval === "string" ? pending.get(approval) : undefined;
    if (typeof approval === "string") pending.delete(approval);
    const cleanedOptions = isAnalysis && options && typeof options === "object" && !Array.isArray(options)
        ? Object.fromEntries(Object.entries(options as LooseRecord)
            .filter(([key]) => key !== "network" && key !== "download" && key !== "allow_large_download"))
        : options;
    const selector = { kind, id, ...(cleanedOptions ? { options: cleanedOptions } : {}) };
    // `ref ancestry` installs just this pinned release asset without taking a sample or custom URL.
    const filename = "wgsextract-ancestry-hgdp1kg-v1.npz";
    if (kind === "ancestry" && (id !== "hgdp1kg-v1" || !ancestry || path.basename(ancestry.file) !== filename)) {
        throw new HttpError(409, "This CLI does not report the expected ancestry reference.");
    }
    if (kind === "ancestry" && ancestry?.installed) return { installed: true };
    const { kind: planKind, plan, origins, files, folders, download_bytes, licences } = kind === "ancestry" && ancestry
        ? { kind: "public-download", plan: ancestry.file, files: [filename], folders: [path.dirname(ancestry.file)],
            origins: ["https://github.com", "https://release-assets.githubusercontent.com"],
            download_bytes: null, licences: ancestryLicence }
        : await publicDownload(address, selector);
    if (planKind !== "public-download" || typeof plan !== "string" || (kind !== "ancestry" && !/^[a-f0-9]{64}$/.test(plan)) ||
        !textList(origins) || !textList(files) || !textList(folders)) {
        throw new HttpError(502, "Could not read the public download plan.");
    }
    const disclosure = {
        origins, files, folders,
        downloadBytes: typeof download_bytes === "number" && download_bytes > 0 ? download_bytes : null,
        ...(textList(licences) ? { licences } : {}),
    };
    return withCurrentNetworkMode(async (mode) => {
        if (mode === "off") return { consent: { ...disclosure, mode: "blocked" } };
        if (typeof approval === "string" && approved?.kind === kind && approved.id === id &&
            approved.plan === plan && approved.mode === mode && approved.expires > Date.now()) {
            if (kind === "ancestry" && ancestry) {
                const ref = path.dirname(path.dirname(ancestry.file));
                const started = await startJob(address, approval, "ref/ancestry",
                    { ref, network: mode, allow_large_download: mode === "low" });
                if (started.kind === "accepted") return { job: { id: started.job.id } };
                if (started.kind === "indeterminate") return { uncertain: true };
                throw new HttpError(409, started.reason);
            }
            try {
                const job = await publicDownload(address, {
                    ...selector, plan, network: mode, allow_large_download: mode === "low",
                }, approval, isAnalysis ? origin : undefined);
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
