import { randomUUID } from "node:crypto";
import type { LooseRecord } from "../../../../shared/types.js";
import { HttpError } from "../errors.js";
import { followJob, getJob, startJob, type JobServerAddress } from "../job-server-client.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute } from "./json.js";

type Operation = "ref/status" | "ref/library-list" | "ref/library-delete";

export function nextReferenceRoutes(context: RequestHandlerContext): PostRoutes {
    async function address() {
        if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
        const server = await context.jobServer?.address();
        if (!server) throw new HttpError(503, "CLI runtime is unavailable");
        return server;
    }

    return {
        "/api/next/references": jsonRoute(context, async () => {
            const server = await address();
            const status = await referenceJob(server, "ref/status", { inventory_only: true });
            const library = referenceLibrary(status);
            const listing = await referenceJob(server, "ref/library-list", library.available ? { ref: library.path } : { catalog_only: true });
            return { status, listing, removalAllowed: library.available && server.referenceRemoval === true };
        }),
        "/api/next/references/remove": jsonRoute(context, async (body) => {
            if (body.confirmed !== true || typeof body.genome !== "string" || !body.genome ||
                typeof body.library !== "string" || typeof body.expected !== "string" || !/^[a-f0-9]{64}$/.test(body.expected)) {
                throw new HttpError(400, "Confirm which catalog reference to remove.");
            }
            const server = await address();
            if (!server.referenceRemoval) throw new HttpError(403, "Reference removal is off on this server.");
            const status = await referenceJob(server, "ref/status", { inventory_only: true });
            const library = referenceLibrary(status);
            if (!library.available || body.library !== library.path) throw new HttpError(409, "The active reference library is unavailable or has changed.");
            return referenceJob(server, "ref/library-delete", { genome: body.genome, ref: library.path, expected: body.expected });
        }),
    };
}

function referenceLibrary(status: LooseRecord) {
    const library = status.referenceLibrary;
    const genomes = status.referenceGenomeLibrary;
    if (!library || typeof library !== "object" || !("path" in library) || typeof library.path !== "string" || !library.path ||
        !("exists" in library) || typeof library.exists !== "boolean") {
        throw new HttpError(502, "The CLI did not report a reference library.");
    }
    const available = !!genomes && typeof genomes === "object" && "available" in genomes && genomes.available === true;
    return { path: library.path, available: library.exists && available };
}

async function referenceJob(server: JobServerAddress, operation: Operation, parameters: LooseRecord = {}): Promise<LooseRecord> {
    const started = await startJob(server, server.clientJobIDs ? randomUUID() : null, operation, { ...parameters, network: "off" });
    if (started.kind === "blocked") throw new HttpError(409, started.reason);
    if (started.kind !== "accepted") throw new HttpError(503, "The CLI did not accept the reference operation.");
    const signal = AbortSignal.timeout(45_000);
    await followJob(server, started.job.id, () => {}, signal);
    const job = await getJob(server, started.job.id, signal);
    if (job.status !== "succeeded") {
        const error = job.error;
        const message = error && typeof error === "object" && "message" in error && typeof error.message === "string"
            ? error.message : "The reference operation did not finish.";
        const conflict = operation === "ref/library-delete" && error && typeof error === "object" && "kind" in error && error.kind === "usage";
        throw new HttpError(conflict ? 409 : 502, message);
    }
    const result = job.result;
    const details = result && typeof result === "object" && "details" in result ? result.details : undefined;
    if (!details || typeof details !== "object" || Array.isArray(details)) throw new HttpError(502, "The CLI did not report reference details.");
    return details as LooseRecord;
}
