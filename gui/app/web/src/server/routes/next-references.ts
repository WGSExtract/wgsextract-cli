import { randomUUID } from "node:crypto";
import path from "node:path";
import type { LooseRecord } from "../../../../shared/types.js";
import { HttpError } from "../errors.js";
import { acquireJobResultLease, withJobSubmission } from "../job-admission-gate.js";
import type { JobServer } from "../job-server.js";
import { followJob, getJob, startJob } from "../job-server-client.js";
import { createReferenceFolders, referenceFolders } from "../reference-folders.js";
import { isLocalDesktopRequest } from "../request-guard.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute } from "./json.js";
import { assertLocalResultRequest } from "./next-job-results.js";
import { reviewReferenceDownload } from "./reference-download.js";
import { referenceResourceAction } from "./reference-resource-action.js";
import { withCurrentWorkspace } from "./workspace.js";

export function nextReferenceRoutes(context: RequestHandlerContext): PostRoutes {
    function requireJobServer() {
        if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
        const server = context.jobServer;
        if (!server) throw new HttpError(503, "CLI runtime is unavailable");
        return server;
    }
    async function address(server = requireJobServer()) {
        const active = await server.address();
        if (!active) throw new HttpError(503, "CLI runtime is unavailable");
        return active;
    }
    return {
        "/api/next/references": async (request, response) => {
            const local = isLocalDesktopRequest(request);
            const route = jsonRoute(context, async () => {
                const jobServer = requireJobServer();
                const server = await address(jobServer);
                const status = await referenceJob(jobServer, "ref/status", { inventory_only: true });
                const library = referenceLibrary(status);
                const listing = await referenceJob(jobServer, "ref/library-list", library.available ? { ref: library.path } : { catalog_only: true });
                return { status, listing, removalAllowed: local && library.available && server.referenceRemoval === true,
                    resourceRemovalAllowed: local && server.destructiveAllowed === true,
                    downloadsAvailable: server.guardedPublicDownload === true, folders: await referenceFolders(context, status) };
            });
            await route(request, response);
        },
        "/api/next/references/folders/create": async (request, response) => {
            const route = jsonRoute(context, async (body) => {
                if (body.confirmed !== true || !Array.isArray(body.expected) || Object.keys(body).length !== 2) {
                    throw new HttpError(400, "Confirm creating the configured reference folders.");
                }
                const jobServer = requireJobServer();
                const status = await referenceJob(jobServer, "ref/status", { inventory_only: true });
                await createReferenceFolders(context, status, body.expected);
                return { ok: true };
            });
            await withCurrentWorkspace(context, () => route(request, response), request);
        },
        "/api/next/references/examples": async (request, response) => {
            const local = isLocalDesktopRequest(request);
            const route = jsonRoute(context, async () => {
                const jobServer = requireJobServer();
                const server = await address(jobServer);
                const [examples, status] = await Promise.all([
                    referenceJob(jobServer, "example-genome/list"),
                    referenceJob(jobServer, "ref/status", { inventory_only: true }),
                ]);
                return { ...examples, testGenome: status.testGenome, downloadsAvailable: server.guardedPublicDownload === true,
                    resourceRemovalAllowed: local && server.destructiveAllowed === true };
            });
            await route(request, response);
        },
        "/api/next/references/download": async (request, response) => {
            const route = jsonRoute(context, async (body) => {
                if (["ancestry", "analysis", "resource", "example-tag", "example-all"].some((kind) => body.kind === kind) || body.options) {
                    assertLocalResultRequest(request, "These downloads are only available on this computer.");
                }
                const jobServer = requireJobServer();
                const origin = typeof request.headers["x-wgse-origin"] === "string" ? request.headers["x-wgse-origin"] : undefined;
                let ancestryInfo: { file: string; installed: boolean } | undefined;
                if (body.kind === "ancestry") {
                    const status = await referenceJob(jobServer, "ref/status", { inventory_only: true });
                    const ancestry = status.ancestry;
                    if (!ancestry || typeof ancestry !== "object" || !("file" in ancestry) ||
                        typeof ancestry.file !== "string" || !("installed" in ancestry) || typeof ancestry.installed !== "boolean") {
                        throw new HttpError(409, "The CLI did not report the ancestry reference.");
                    }
                    ancestryInfo = { file: ancestry.file, installed: ancestry.installed };
                }
                const run = async () => reviewReferenceDownload(await address(jobServer), body, ancestryInfo, origin);
                return typeof body.approval === "string" ? withJobSubmission(jobServer, run) : run();
            });
            await withCurrentWorkspace(context, () => route(request, response), request);
        },
        "/api/next/references/resource": async (request, response) => {
            assertLocalResultRequest(request, "Reference operations are only available on this computer.");
            const route = jsonRoute(context, async (body) => {
                const jobServer = requireJobServer();
                const server = await address(jobServer);
                return referenceResourceAction(
                    server,
                    body,
                    (op, parameters) => referenceJob(jobServer, op, parameters),
                    (op, parameters) => withJobSubmission(jobServer, async () => {
                        const current = await address(jobServer);
                        return startJob(current, current.clientJobIDs ? randomUUID() : null, op, parameters);
                    }),
                );
            });
            await withCurrentWorkspace(context, () => route(request, response), request);
        },
        "/api/next/references/check": jsonRoute(context, async (body) => {
            const { action, file, aligner } = body;
            if ((action !== "index" && action !== "verify" && action !== "count-ns") || typeof file !== "string" ||
                (aligner !== undefined && (action !== "index" || (aligner !== "bwa" && aligner !== "bwa-mem2"))) ||
                Object.keys(body).some((key) => !["action", "file", "aligner"].includes(key))) {
                throw new HttpError(400, "Select a local reference to check.");
            }
            const jobServer = requireJobServer();
            const { genomes, referenceGenomeLibrary } = await referenceJob(jobServer, "ref/status", { inventory_only: true });
            if (!Array.isArray(genomes) || !referenceGenomeLibrary || typeof referenceGenomeLibrary !== "object" ||
                !("path" in referenceGenomeLibrary) || typeof referenceGenomeLibrary.path !== "string" ||
                !("available" in referenceGenomeLibrary) || referenceGenomeLibrary.available !== true ||
                file !== path.basename(file) || !genomes.some((entry) => entry?.name === file && entry.indexing !== true)) {
                throw new HttpError(409, "The reference is unavailable or already being indexed.");
            }
            const refPath = path.join(referenceGenomeLibrary.path, file);
            const started = await withJobSubmission(jobServer, async () => {
                const server = await address(jobServer);
                return startJob(server, server.clientJobIDs ? randomUUID() : null, `ref/${action}`, {
                    ref: refPath, network: "off",
                    ...(aligner ? { aligner } : {}),
                });
            });
            if (started.kind !== "accepted") throw new HttpError(503, "The CLI did not accept the reference check.");
            return { job: { id: started.job.id } };
        }),
        "/api/next/references/remove": async (request, response) => {
            assertLocalResultRequest(request, "Reference removal is only available on this computer.");
            const route = jsonRoute(context, async (body) => {
                if (body.confirmed !== true || typeof body.genome !== "string" || !body.genome ||
                    typeof body.library !== "string" || typeof body.expected !== "string" || !/^[a-f0-9]{64}$/.test(body.expected)) {
                    throw new HttpError(400, "Confirm which catalog reference to remove.");
                }
                const jobServer = requireJobServer();
                const server = await address(jobServer);
                if (!server.referenceRemoval) throw new HttpError(403, "Reference removal is off on this server.");
                const status = await referenceJob(jobServer, "ref/status", { inventory_only: true });
                const library = referenceLibrary(status);
                if (!library.available || body.library !== library.path) throw new HttpError(409, "The active reference library is unavailable or has changed.");
                return referenceJob(jobServer, "ref/library-delete", { genome: body.genome, ref: library.path, expected: body.expected });
            });
            await route(request, response);
        },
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

async function referenceJob(jobServer: JobServer, operation: string, parameters: LooseRecord = {}): Promise<LooseRecord> {
    const { server, started, releaseReader } = await withJobSubmission(jobServer, async () => {
        const server = await jobServer.address();
        if (!server) throw new HttpError(503, "CLI runtime is unavailable");
        const started = await startJob(server, server.clientJobIDs ? randomUUID() : null, operation, { ...parameters, network: "off" });
        const releaseReader = started.kind === "accepted" ? acquireJobResultLease(jobServer, server) : undefined;
        return { server, started, releaseReader };
    });
    try {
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
    } finally {
        releaseReader?.();
    }
}
