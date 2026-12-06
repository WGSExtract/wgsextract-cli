import { randomUUID } from "node:crypto";
import path from "node:path";
import type { LooseRecord } from "../../../../shared/types.js";
import { HttpError } from "../errors.js";
import { startJob, type JobServerAddress, type StartJobResult } from "../job-server-client.js";

const resources = new Set(["gene-map", "dbsnp", "cytobands", "microarray-targets", "aadr", "ybrowse", "test-genome", "vep"]);
const vepChoices = new Set(["species", "assembly", "vep_version", "engine"]);
const builds = new Set(["hg19", "hg38"]);

function object(value: unknown): LooseRecord {
    return value && typeof value === "object" && !Array.isArray(value) ? value as LooseRecord : {};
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
        (options !== undefined && options !== choices) ||
        Object.keys(body).some((key) => !["resource", "action", "expected", "confirmed", "options"].includes(key)) ||
        Object.keys(choices).some((key) => resource === "vep" ? !vepChoices.has(key) : key !== "build") ||
        (choices.build !== undefined && (typeof choices.build !== "string" || !builds.has(choices.build))) ||
        ((resource === "dbsnp" || resource === "cytobands") && !choices.build)) {
        throw new HttpError(400, "Select a reference resource and supported action.");
    }
    if (action === "remove" && (confirmed !== true || typeof expected !== "string")) {
        throw new HttpError(400, "Confirm removing the selected reference resource.");
    }
    if (action === "remove" && !server.destructiveAllowed) {
        throw new HttpError(403, "Resource removal is off on this server.");
    }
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
            if (expected !== location) throw new HttpError(409, "The reference folder changed. Refresh and verify again.");
            return { checked: await query("ref/status", {
                ...params, verify_resource: resource, resource_build: choices.build ?? "hg38",
            }) };
        }
        if (resource === "dbsnp" || resource === "cytobands") params.build = choices.build;
    }
    if (expected !== location) throw new HttpError(409, "The configured location changed. Refresh and try again.");
    if (action === "remove" && resource !== "vep") params.delete = true;
    const started = await submit(operation, { ...params, network: "off" });
    if (started.kind === "blocked") throw new HttpError(409, started.reason);
    if (started.kind !== "accepted") throw new HttpError(503, started.reason);
    return { job: { id: started.job.id } };
}
