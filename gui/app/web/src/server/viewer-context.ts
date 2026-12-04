import { stat } from "node:fs/promises";
import type { LooseRecord } from "../../../shared/types.js";
import { HttpError } from "./errors.js";
import { localJobServerURL } from "./local-job-server-url.js";
import type { RequestHandlerContext } from "./routes/context.js";
import type { FileRecord } from "./routes/next-job-results.js";
import { matchesRecordedMtime, recordedTime } from "./saved-file-mtime.js";
import { isMissingViewerPath, type ViewerFiles } from "./viewer-files.js";
import { openLibraryViewer, viewerLibraries } from "./viewer-session.js";
import { isLocalViewerPath, sameViewerOutput, viewerScope } from "./viewer-scope.js";

type LibraryFile = { id: string; location?: string; status: string };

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
    let output: FileRecord | undefined;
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
            const job = await snapshot.json() as { id: string; status: string; result?: { outputs?: FileRecord[] } };
            if (job.id !== jobId || !["succeeded", "failed", "cancelled", "interrupted"].includes(job.status)) {
                return { problem: "trackUnavailable" };
            }
            output = job.result?.outputs?.[outputIndex];
            input = output?.exists === false ? undefined : output?.path;
        }
        if (!input) return { problem: "trackMissing" };
        if (!isLocalViewerPath(input)) return { problem: "trackDenied" };

        const discovery = await read("");
        if (!discovery.ok) {
            await discovery.body?.cancel();
            return { problem: "libraryUnavailable" };
        }
        const { allowed_paths: roots } = await discovery.json() as { allowed_paths?: unknown };
        if (!Array.isArray(roots)) return { problem: "trackDenied" };
        const authorize = await viewerScope(roots);
        const requested = await authorize(input);
        const savedTime = recordedTime(output?.mtime);
        const scopedPath = async (file: string) => {
            // Contextual grants contain one primary file and its discovered index.
            const canonical = await authorize(file, file !== requested);
            if (file === requested && output) {
                const info = await stat(canonical, { bigint: true });
                if (!await sameViewerOutput(output.canonical_path ?? output.path, canonical) ||
                    (typeof output.size_bytes === "number" && Number(info.size) !== output.size_bytes) ||
                    !matchesRecordedMtime(info.mtimeNs, savedTime)) {
                    throw new HttpError(409, "trackChanged");
                }
            }
            return canonical;
        };
        const current = async () => !signal.aborted && !context.setupContextChanging && jobServer === context.jobServer &&
            jobServer.activeAddress() === address && key === (await viewerLibraries(context)).key;
        if (!await current()) return { problem: "libraryUnavailable" };
        const opened = await openLibraryViewer(requested, "", context, files, [], undefined, scopedPath);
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
