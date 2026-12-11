import { createHash } from "node:crypto";
import { realpath } from "node:fs/promises";
import path from "node:path";
import type { BrowsePickerListing } from "../../../../shared/types.js";
import { HttpError } from "../errors.js";
import { openJobServerResponse, type JobServerAddress } from "../job-server-client.js";
import { checkFile, localAbsolute, savedFallbackRoot, type FileRecord } from "./next-job-results.js";

export const artifactRoute = /^\/v1\/jobs\/([A-Za-z0-9-]+)\/(variants|report)$/;

export async function readJobServerJSON<T>(address: JobServerAddress, target: string, signal: AbortSignal, headers: Record<string, string> = {}): Promise<T> {
    const response = await openJobServerResponse(address, "GET", target, headers, undefined, signal)
        .catch(() => { throw new HttpError(502, "Could not read the local job server."); });
    const status = response.statusCode ?? 502;
    if (status !== 200 || !response.headers["content-type"]?.startsWith("application/json")) {
        response.destroy();
        throw new HttpError(status >= 400 && status < 500 ? status : 502, "Could not read the local selection or job receipt.");
    }
    const chunks: Buffer[] = [];
    let bytes = 0;
    for await (const chunk of response) {
        bytes += chunk.length;
        if (bytes > 16 * 1024 ** 2) throw new HttpError(502, "The local job server response is too large.");
        chunks.push(chunk);
    }
    try { return JSON.parse(Buffer.concat(chunks).toString("utf8")) as T; }
    catch { throw new HttpError(502, "The local job server returned an invalid response."); }
}

export async function allowedPaths(address: JobServerAddress, signal: AbortSignal) {
    const { allowed_paths: roots } = await readJobServerJSON<{ allowed_paths?: unknown }>(address, "/v1", signal);
    if (!Array.isArray(roots)) throw new HttpError(502, "The job server did not report its allowed folders.");
    return roots.filter(localAbsolute);
}

function inside(root: string, file: string) {
    const relative = path.relative(root, file);
    return relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

function checkQuery(query: URLSearchParams, allowed: ReadonlySet<string>) {
    const seen = new Set<string>();
    for (const [key, value] of query) {
        if (!allowed.has(key) || seen.has(key) || value.length > 4096) {
            throw new HttpError(400, "Unexpected or repeated tool parameter.", "usage");
        }
        seen.add(key);
    }
}

const browseParams = new Set(["root", "path", "picker", "files"]);
type BrowseEntry = { root: string; path: string; name: string; kind: string };
const relativeParts = (value: string) => value === "" ? [] : value.split("/");

export async function browsePicker(address: JobServerAddress, query: URLSearchParams, signal: AbortSignal): Promise<BrowsePickerListing> {
    checkQuery(query, browseParams);
    if (query.get("picker") !== "1" || (query.has("files") && query.get("files") !== "all")) throw new HttpError(400, "Unknown picker mode.", "usage");
    const rootId = query.get("root") ?? "";
    const relative = query.get("path") ?? "";
    const browseQuery = new URLSearchParams({ root: rootId, path: relative });
    if (query.has("files")) browseQuery.set("files", "all");
    const listing = await readJobServerJSON<{ entries: BrowseEntry[]; truncated: boolean }>(address, `/v1/browse?${browseQuery}`, signal);
    const roots = new Map((await allowedPaths(address, signal)).map((root) => [
        // Same identifier as the CLI's explicit-root listing (os.fsencode uses UTF-8).
        createHash("sha256").update(root).digest("hex"), root,
    ]));
    const resolve = (id: string, value: string) => {
        const root = roots.get(id);
        const parts = relativeParts(value);
        if (!root || parts.some((part) => !part || part === "." || part === ".." || /[\\:\0]/.test(part))) return;
        const resolved = path.join(root, ...parts);
        return inside(root, resolved) ? resolved : undefined;
    };
    const folder = rootId ? resolve(rootId, relative) : undefined;
    return {
        ...listing,
        // Paths only come from the CLI's current guarded listing, not a supplied absolute name.
        entries: listing.entries.flatMap((entry) => {
            const absolute = resolve(entry.root, entry.path);
            return absolute ? [{ ...entry, absolute }] : [];
        }),
        ...(folder ? { folder } : {}),
    };
}

/** Re-list through the CLI guard; an absolute path from the browser is not a grant. */
export async function resolveBrowseSelection(address: JobServerAddress, selection: unknown, kind: "directory" | "file", signal: AbortSignal) {
    if (typeof selection !== "object" || !selection || !("root" in selection) || !("path" in selection) ||
        typeof selection.root !== "string" || !/^[a-f0-9]{64}$/.test(selection.root) || typeof selection.path !== "string") {
        throw new HttpError(400, "Invalid picker selection.");
    }
    const relative = selection.path;
    const query = new URLSearchParams({ picker: "1", files: "all", root: selection.root,
        path: kind === "directory" ? relative : relative.split("/").slice(0, -1).join("/") });
    const listing = await browsePicker(address, query, signal);
    const selected = kind === "directory" ? listing.folder
        : listing.entries.find((entry) => entry.root === selection.root && entry.path === relative && entry.kind === "file")?.absolute;
    const canonical = selected && await realpath(selected).catch(() => undefined);
    if (!canonical || path.relative(selected, canonical) !== "") {
        throw new HttpError(403, "This selection is not available in the allowed folders.");
    }
    return canonical;
}

const variantFilters = new Set(["gene", "rsid", "region", "clinvar", "min_confidence", "cursor"]);
const reportFilters = new Set(["section"]);
const variantDatabase = (file: FileRecord) => file.role === "variant_database" && /_variants\.sqlite$/.test(file.path);
const variantTable = (file: FileRecord) => file.role === "variant_table" && /_variants\.(?:tsv|parquet)$/.test(file.path);
const reportJson = (file: FileRecord) => file.role === "report_json" && /_personal_report\.json$/.test(file.path);

export async function savedArtifact(address: JobServerAddress, url: URL, signal: AbortSignal, bundleRoot?: string) {
    const match = artifactRoute.exec(url.pathname);
    if (!match) throw new HttpError(404, "Unknown tool artifact.");
    const [, id, kind] = match;
    const variants = kind === "variants";
    checkQuery(url.searchParams, variants ? variantFilters : reportFilters);
    const expectedOp = variants ? "vcf/export" : "report";
    const desktop = bundleRoot !== undefined && Boolean(address.desktopToken && address.token === address.desktopToken);
    const job = await readJobServerJSON<{ id?: string; status?: string; op?: string; result?: { outputs?: FileRecord[] }; output_fallback?: { destination?: unknown } }>(
        address, `/v1/jobs/${id}`, signal, desktop ? { "X-WGSE-Job-Inputs": "1" } : {},
    );
    if (job.id !== id || job.op !== expectedOp || job.status !== "succeeded") {
        throw new HttpError(404, "This job has no saved result of that type.");
    }
    const outputs = (job.result?.outputs ?? []).filter((file) => file.exists === true && localAbsolute(file.path));
    const artifact = variants ? outputs.find(variantDatabase) ?? outputs.find(variantTable) : outputs.find(reportJson);
    if (!artifact) throw new HttpError(404, "This job did not save a readable artifact.");
    const roots = await allowedPaths(address, signal);
    const fallback = desktop ? await savedFallbackRoot(bundleRoot, job.output_fallback?.destination) : undefined;
    const checked = await checkFile(artifact, fallback ? [...roots, fallback] : roots);
    if (checked.state === "missing") throw new HttpError(404, "The saved file was moved or deleted.");
    if (checked.state === "changed") throw new HttpError(409, "The saved file changed after this job finished.");
    if (checked.state !== "available") throw new HttpError(403, "The saved file is no longer accessible.");
    const query = new URLSearchParams(url.searchParams);
    query.set("path", checked.resolved);
    if (variants) query.set("limit", "25");
    return fallback ? `/v1/jobs/${id}/${kind}?${query}` : `/v1/${kind}?${query}`;
}
