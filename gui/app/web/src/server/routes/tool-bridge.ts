import { createHash } from "node:crypto";
import { realpath, stat } from "node:fs/promises";
import path from "node:path";
import { errnoCode, HttpError } from "../errors.js";
import { openJobServerResponse, type JobServerAddress } from "../job-server-client.js";

export const artifactRoute = /^\/v1\/jobs\/([A-Za-z0-9-]+)\/(variants|report)$/;

async function read<T>(address: JobServerAddress, target: string, signal: AbortSignal): Promise<T> {
    const response = await openJobServerResponse(address, "GET", target, {}, undefined, signal)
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

async function allowedPaths(address: JobServerAddress, signal: AbortSignal) {
    const { allowed_paths: roots } = await read<{ allowed_paths?: unknown }>(address, "/v1", signal);
    if (!Array.isArray(roots)) throw new HttpError(502, "The job server did not report its allowed folders.");
    return roots.filter((root): root is string => typeof root === "string" && localAbsolute(root));
}

function localAbsolute(file: string) {
    return path.isAbsolute(file) && !file.includes("\0") &&
        (process.platform !== "win32" || /^[A-Za-z]:[\\/]/.test(file));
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

const browseParams = new Set(["root", "path", "picker"]);
type BrowseEntry = { root: string; path: string; name: string; kind: string };
const relativeParts = (value: string) => value === "" ? [] : value.split("/");

export async function browsePicker(address: JobServerAddress, query: URLSearchParams, signal: AbortSignal) {
    checkQuery(query, browseParams);
    if (query.get("picker") !== "1") throw new HttpError(400, "Unknown picker mode.", "usage");
    const rootId = query.get("root") ?? "";
    const relative = query.get("path") ?? "";
    const browseQuery = new URLSearchParams({ root: rootId, path: relative });
    const listing = await read<{ entries: BrowseEntry[]; truncated: boolean }>(address, `/v1/browse?${browseQuery}`, signal);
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
    return {
        ...listing,
        // Paths only come from the CLI's current guarded listing, not a supplied absolute name.
        entries: listing.entries.flatMap((entry) => {
            const absolute = resolve(entry.root, entry.path);
            return absolute ? [{ ...entry, absolute }] : [];
        }),
        folder: rootId ? resolve(rootId, relative) : undefined,
    };
}

const variantFilters = new Set(["gene", "rsid", "region", "clinvar", "min_confidence", "cursor"]);
const reportFilters = new Set(["section"]);
type Output = { path: string; exists?: boolean; mtime?: string; size_bytes?: number; role?: string };
const variantDatabase = (file: Output) => file.role === "variant_database" && /_variants\.sqlite$/.test(file.path);
const variantTable = (file: Output) => file.role === "variant_table" && /_variants\.(?:tsv|parquet)$/.test(file.path);
const reportJson = (file: Output) => file.role === "report_json" && /_personal_report\.json$/.test(file.path);

export async function savedArtifact(address: JobServerAddress, url: URL, signal: AbortSignal) {
    const match = artifactRoute.exec(url.pathname);
    if (!match) throw new HttpError(404, "Unknown tool artifact.");
    const [, id, kind] = match;
    const variants = kind === "variants";
    checkQuery(url.searchParams, variants ? variantFilters : reportFilters);
    const expectedOp = variants ? "vcf/table" : "report";
    const job = await read<{ id?: string; status?: string; op?: string; result?: { outputs?: Output[] } }>(
        address, `/v1/jobs/${id}`, signal,
    );
    if (job.id !== id || job.op !== expectedOp || job.status !== "succeeded") {
        throw new HttpError(404, "This job has no saved result of that type.");
    }
    const outputs = (job.result?.outputs ?? []).filter((file) => file.exists === true && localAbsolute(file.path));
    const artifact = variants ? outputs.find(variantDatabase) ?? outputs.find(variantTable) : outputs.find(reportJson);
    if (!artifact) throw new HttpError(404, "This job did not save a readable artifact.");
    const roots = await allowedPaths(address, signal);
    if (!roots.some((root) => inside(root, artifact.path))) throw new HttpError(403, "The saved file is outside the allowed folders.");
    try {
        const file = await realpath(artifact.path);
        if (path.relative(artifact.path, file) !== "") throw new HttpError(403, "The saved file no longer resolves to its original path.");
        const info = await stat(file);
        if (!info.isFile()) throw new HttpError(403, "The saved artifact is not a regular file.");
        const mtime = artifact.mtime ? Date.parse(artifact.mtime) : NaN;
        if ((artifact.size_bytes !== undefined && artifact.size_bytes !== info.size)
            || (Number.isFinite(mtime) && Math.abs(mtime - info.mtimeMs) >= 2)) {
            throw new HttpError(409, "The saved file changed after this job finished.");
        }
    } catch (error) {
        if (error instanceof HttpError) throw error;
        if (["ENOENT", "ENOTDIR"].includes(errnoCode(error) ?? "")) throw new HttpError(404, "The saved file was moved or deleted.");
        throw new HttpError(403, "The saved file is no longer accessible.");
    }
    const query = new URLSearchParams(url.searchParams);
    query.set("path", artifact.path);
    if (variants) query.set("limit", "25");
    return `/v1/${kind}?${query}`;
}
