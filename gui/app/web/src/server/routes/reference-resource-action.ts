import { randomUUID } from "node:crypto";
import path from "node:path";
import type { LooseRecord } from "../../../../shared/types.js";
import { HttpError } from "../errors.js";
import { startJob, type JobServerAddress, type StartJobResult } from "../job-server-client.js";

const resources = new Set([
    "bootstrap", "gene-map", "dbsnp", "cytobands", "microarray-targets", "aadr", "ancestry", "ybrowse", "test-genome", "vep",
    "clinvar", "revel", "gnomad", "cadd", "gerp", "phylop", "spliceai", "alphamissense", "pharmgkb",
]);
const perBuildResources = new Set(["dbsnp", "cytobands", "cadd", "gerp", "phylop"]);
const vepChoices = new Set(["species", "assembly", "vep_version", "engine"]);
const builds = new Set(["hg19", "hg38"]);
const gnomadReleases = new Set(["2.1.1", "4.1"]);

function object(value: unknown): LooseRecord {
    return value && typeof value === "object" && !Array.isArray(value) ? value as LooseRecord : {};
}

function validChoices(resource: string, action: string, choices: LooseRecord): boolean {
    const keys = Object.keys(choices);
    if (resource === "vep") return keys.every((key) => vepChoices.has(key));
    if (resource === "gnomad" && action === "remove") {
        return keys.length === 1 && keys[0] === "release" &&
            typeof choices.release === "string" && gnomadReleases.has(choices.release);
    }
    if (resource === "gnomad" && action === "verify") {
        if (keys.some((key) => key !== "build" && key !== "release")) return false;
        if (choices.build !== undefined && (typeof choices.build !== "string" || !builds.has(choices.build))) return false;
        if (typeof choices.release !== "string" || !gnomadReleases.has(choices.release)) return false;
        return choices.release !== "4.1" || choices.build !== "hg19";
    }
    if (keys.some((key) => key !== "build")) return false;
    if (choices.build !== undefined && (typeof choices.build !== "string" || !builds.has(choices.build))) return false;
    return !perBuildResources.has(resource) || choices.build !== undefined;
}

function assertRemovalAllowed(server: JobServerAddress) {
    if (!server.destructiveAllowed) {
        throw new HttpError(403, "Resource removal is off on this server.");
    }
}

export async function referenceResourceAction(
    server: JobServerAddress,
    body: LooseRecord,
    query: (op: string, params: LooseRecord) => Promise<LooseRecord>,
    submit: (op: string, params: LooseRecord) => Promise<StartJobResult> = (op, params) =>
        startJob(server, server.clientJobIDs ? randomUUID() : null, op, params),
) {
    const { resource, action, expected, confirmed, options } = body;
    const choices = object(options);
    if (typeof resource !== "string" || !resources.has(resource) ||
        (action !== "verify" && action !== "remove") ||
        (resource === "bootstrap" && action === "remove") ||
        (options !== undefined && options !== choices) ||
        Object.keys(body).some((key) => !["resource", "action", "expected", "confirmed", "options"].includes(key)) ||
        !validChoices(resource, action, choices)) {
        throw new HttpError(400, "Select a reference resource and supported action.");
    }
    if (action === "remove" && (confirmed !== true || typeof expected !== "string")) {
        throw new HttpError(400, "Confirm removing the selected reference resource.");
    }
    if (action === "remove") assertRemovalAllowed(server);
    const status = await query("ref/status", { inventory_only: true });
    const root = object(status.referenceLibrary).path;
    let operation = `ref/${resource}`;
    let params: LooseRecord = {};
    let location = root;
    if (resource === "test-genome") {
        const testGenome = object(status.testGenome);
        location = testGenome.path;
        if (typeof location !== "string" || testGenome.status === "unavailable")
            throw new HttpError(409, "The test genome location is unavailable.");
        params = { mygenomes_library: path.dirname(location) };
        if (action === "verify") {
            if (expected !== location) throw new HttpError(409, "The test genome location changed. Refresh and check again.");
            return { checked: await query(operation, params) };
        }
    } else if (resource === "vep") {
        location = object(status.vepCache).path;
        if (typeof location !== "string") throw new HttpError(409, "The VEP cache location is unavailable.");
        operation = action === "verify" ? "vep/verify" : "vep/delete";
        params = { ...choices, vep_cache: location };
    } else {
        if (typeof root !== "string" || object(status.referenceLibrary).exists !== true)
            throw new HttpError(409, "The reference data library is unavailable.");
        params = { ref: root };
        if (action === "verify" && resource !== "cytobands") {
            operation = "ref/status";
            params = {
                ...params,
                verify_resource: resource,
                resource_build: choices.build ?? "hg38",
                ...(resource === "gnomad" ? { resource_release: choices.release } : {}),
            };
        } else {
            if (perBuildResources.has(resource)) params.build = choices.build;
            if (resource === "gnomad") params.release = choices.release;
        }
    }
    if (expected !== location) throw new HttpError(409, "The configured location changed. Refresh and try again.");
    if (action === "remove" && resource !== "vep") params.delete = true;
    const started = await submit(operation, { ...params, network: "off" });
    if (started.kind === "blocked") throw new HttpError(409, started.reason);
    if (started.kind !== "accepted") throw new HttpError(503, started.reason);
    return { job: { id: started.job.id } };
}
