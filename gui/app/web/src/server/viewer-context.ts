import { stat } from "node:fs/promises";
import path from "node:path";
import type { LooseRecord } from "../../../shared/types.js";
import { HttpError } from "./errors.js";
import { localJobServerURL } from "./local-job-server-url.js";
import type { RequestHandlerContext } from "./routes/context.js";
import { isMissingViewerPath, localViewerPath, type ViewerFiles } from "./viewer-files.js";
import { openLibraryViewer, viewerLibraries } from "./viewer-session.js";

type LibraryFile = { id: string; location?: string; status: string };
type ResultOutput = { path: string; exists?: boolean; size_bytes?: number; mtime?: string; canonical_path?: string };

function localAbsolute(file: unknown): file is string {
    return typeof file === "string" && path.isAbsolute(file) && !file.includes("\0") &&
        !/^[/\\]{2}/.test(file) && (process.platform !== "win32" || /^[A-Za-z]:[\\/]/.test(file));
}

function within(root: string, file: string) {
    const relative = path.relative(root, file);
    return relative !== "" && relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

/** Re-read provenance from the local CLI. The caller cannot supply a path, extra tracks or a reference. */
export async function openContextViewer(body: LooseRecord, context: RequestHandlerContext, files: ViewerFiles, signal: AbortSignal) {
    const { fileId, jobId, outputIndex } = body;
    const library = body.source === "library" && typeof fileId === "string" && /^[a-f0-9]{64}$/.test(fileId);
    const result = body.source === "result" && typeof jobId === "string" && /^[A-Za-z0-9-]{1,128}$/.test(jobId) &&
        typeof outputIndex === "number" && Number.isSafeInteger(outputIndex) && outputIndex >= 0;
    if (!library && !result) throw new HttpError(400, "Invalid viewer selection.");
    if (context.manifest.id !== "wgs-extract") throw new HttpError(403, "The viewer requires the WGS Extract bundle.");
    const jobServer = context.jobServer;
    const address = jobServer?.activeAddress();
    const base = address && localJobServerURL(address.url);
    if (!jobServer || !address || !base) return { problem: "libraryUnavailable" };
    const read = (suffix: string) => fetch(`${base}${suffix}`, {
        headers: { authorization: `Bearer ${address.token}` }, redirect: "error",
        signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
    });

    let input: string | undefined;
    let output: ResultOutput | undefined;
    try {
        const { key } = await viewerLibraries(context);
        if (library) {
            const snapshot = await read("/library?include_unlisted=1");
            if (!snapshot.ok) {
                await snapshot.body?.cancel();
                return { problem: "libraryUnavailable" };
            }
            const { people, unassigned } = await snapshot.json() as { people: { files: LibraryFile[]; removed?: boolean }[]; unassigned: LibraryFile[] };
            const file = [...people.filter((person) => !person.removed).flatMap((person) => person.files), ...unassigned]
                .find((file) => file.id === fileId);
            if (file?.status === "being_made") return { problem: "trackUnavailable" };
            input = file?.location;
        } else if (result) {
            const snapshot = await read(`/jobs/${jobId}`);
            if (!snapshot.ok) {
                await snapshot.body?.cancel();
                return { problem: snapshot.status === 404 ? "trackMissing" : "libraryUnavailable" };
            }
            const job = await snapshot.json() as { id: string; status: string; result?: { outputs?: ResultOutput[] } };
            if (job.id !== jobId || !["succeeded", "failed", "cancelled", "interrupted"].includes(job.status)) {
                return { problem: "trackUnavailable" };
            }
            output = job.result?.outputs?.[outputIndex];
            input = output?.exists === false ? undefined : output?.path;
        }
        if (!input) return { problem: "trackMissing" };
        if (!localAbsolute(input)) return { problem: "trackDenied" };

        const discovery = await read("");
        if (!discovery.ok) {
            await discovery.body?.cancel();
            return { problem: "libraryUnavailable" };
        }
        const { allowed_paths: roots } = await discovery.json() as { allowed_paths?: unknown };
        if (!Array.isArray(roots)) return { problem: "trackDenied" };
        const allowed = roots.filter(localAbsolute);
        const requested = input;
        const scopedPath = async (file: string) => {
            // CLI discovery reports canonical roots; re-resolving a replaced root would widen access.
            if (!localAbsolute(file) || !allowed.some((root) => within(root, file))) throw new HttpError(403, "trackDenied");
            const canonical = await localViewerPath(file);
            if (path.relative(canonical, file) !== "" || !allowed.some((root) => within(root, canonical))) {
                throw new HttpError(403, "trackDenied");
            }
            if (file === requested && output) {
                const info = await stat(canonical);
                const mtime = Date.parse(output.mtime ?? "");
                if ((output.canonical_path && path.relative(output.canonical_path, canonical) !== "") ||
                    (typeof output.size_bytes === "number" && info.size !== output.size_bytes) ||
                    (Number.isFinite(mtime) && Math.abs(info.mtimeMs - mtime) > 1)) {
                    throw new HttpError(409, "trackChanged");
                }
            }
            return canonical;
        };
        const current = async () => !signal.aborted && !context.setupContextChanging && jobServer === context.jobServer &&
            jobServer.activeAddress() === address && key === (await viewerLibraries(context)).key;
        if (!await current()) return { problem: "libraryUnavailable" };
        const opened = await openLibraryViewer(input, "", context, files, [], undefined, scopedPath);
        if ("id" in opened) {
            try {
                if (await current()) return opened;
            } catch {
                // A failed recheck must not leave the grant active.
            }
            files.revoke(opened.id);
            return { problem: "libraryUnavailable" };
        }
        return opened;
    } catch (error) {
        if (isMissingViewerPath(error)) return { problem: "trackMissing" };
        if (error instanceof HttpError && error.status === 403) return { problem: "trackDenied" };
        if (error instanceof HttpError && error.message === "trackChanged") return { problem: "trackChanged" };
        return { problem: "libraryUnavailable" };
    }
}
