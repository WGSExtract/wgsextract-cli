import { stat } from "node:fs/promises";
import path from "node:path";
import type { LooseRecord } from "../../../shared/types.js";
import { viewerResultLocus } from "../../../shared/viewer-result.js";
import { isViewerBuild, resultSampleTrack } from "../../../shared/viewer-rows.js";
import { isOnlineOnlyPath } from "./cloud-offline.js";
import { HttpError } from "./errors.js";
import { localJobServerURL } from "./local-job-server-url.js";
import type { RequestHandlerContext } from "./routes/context.js";
import type { FileRecord } from "./routes/next-job-results.js";
import { matchesRecordedMtime, recordedTime } from "./saved-file-mtime.js";
import { isMissingViewerPath, type ViewerFiles } from "./viewer-files.js";
import { openLibraryViewer, viewerLibraries } from "./viewer-session.js";
import { isLocalViewerPath, sameViewerOutput, viewerScope } from "./viewer-scope.js";

type LibraryFile = { id: string; location?: string; status: string };
type LibrarySnapshot = {
    people: { files: LibraryFile[]; removed?: boolean }[];
    unassigned: LibraryFile[];
    unlisted?: LibraryFile[];
};

// Bounds on one request's approvals: a path no longer than PATH_MAX. viewer_reference.py
// names no more files than this cap leaves room for (MAX_APPROVED_ONLINE_ONLY).
const maxApprovedOnlineOnly = 64;
const maxApprovedPathLength = 4096;

/**
 * The online-only files the person approved after the viewer named them; nothing else online-only
 * is read. Each is absolute, so it can't be read as an option. Undefined when there are too many.
 */
function approvedOnlineOnlyPaths(value: unknown): string[] | undefined {
    if (value === undefined) return [];
    if (Array.isArray(value) && value.every((file: unknown): file is string =>
        typeof file === "string" && file.length <= maxApprovedPathLength && !file.includes("\0") && path.isAbsolute(file))) {
        return value.length <= maxApprovedOnlineOnly ? value : undefined;
    }
    throw new HttpError(400, "Invalid online-only approvals.");
}

function onlineOnlyProblem(file: string) {
    return { problem: "trackOnlineOnly", fileName: path.basename(file), onlineOnlyPaths: [file] };
}

/** Re-read provenance from the local CLI. The caller may choose a locus but no paths or reference. */
export async function openContextViewer(body: LooseRecord, context: RequestHandlerContext, files: ViewerFiles, signal: AbortSignal) {
    const { fileId, jobId, outputIndex, locus, build } = body;
    const library = body.source === "library" && typeof fileId === "string" && /^[a-f0-9]{64}$/.test(fileId);
    const validJob = typeof jobId === "string" && /^[A-Za-z0-9-]{1,128}$/.test(jobId);
    const jobInput = body.source === "job-input" && validJob;
    const result = body.source === "result" && validJob &&
        typeof outputIndex === "number" && Number.isSafeInteger(outputIndex) && outputIndex >= 0;
    if (!library && !result && !jobInput) throw new HttpError(400, "Invalid viewer selection.");
    if (locus !== undefined && (typeof locus !== "string" || locus.length > 128)) throw new HttpError(400, "Invalid viewer locus.");
    if (build !== undefined && !isViewerBuild(build)) throw new HttpError(400, "Invalid viewer build.");
    const approvals = approvedOnlineOnlyPaths(body.approvedOnlineOnly);
    if (context.manifest.id !== "wgs-extract") throw new HttpError(403, "The viewer requires the WGS Extract bundle.");
    if (!approvals) return { problem: "onlineOnlyTooMany" };
    const approved = new Set(approvals);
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
    let position = locus ?? "";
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
            if (file?.status === "online_only" && file.location && !approved.has(file.location)) {
                return onlineOnlyProblem(file.location);
            }
            input = file?.location;
        } else if (result || jobInput) {
            const snapshot = await read(`/jobs/${jobId}`);
            if (!snapshot.ok) {
                await snapshot.body?.cancel();
                return { problem: snapshot.status === 404 ? "trackMissing" : "libraryUnavailable" };
            }
            const job = await snapshot.json() as {
                id: string; status: string;
                result?: { inputs?: FileRecord[]; outputs?: FileRecord[]; metrics?: { locus?: string } };
            };
            if (job.id !== jobId || !["succeeded", "failed", "cancelled", "interrupted"].includes(job.status)) {
                return { problem: "trackUnavailable" };
            }
            if (result) {
                output = job.result?.outputs?.[outputIndex];
                if (output && job.result) position ||= viewerResultLocus(job.result, output);
            } else if (job.result) {
                const track = resultSampleTrack({ raw: job.result });
                output = job.result.inputs?.find((file) => file.role === "input" && file.path === track && file.exists !== false);
            }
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
        // The track was approved as the Library or job named it; the script reads it by its canonical path.
        const trackApproved = approved.has(input) || approved.has(requested);
        if (!library && !trackApproved) {
            if (await isOnlineOnlyPath(requested, { signal, checkOnlineOnly: context.isOnlineOnlyPath })) {
                return onlineOnlyProblem(requested);
            }
            const snapshot = await read("/library?include_unlisted=1");
            if (snapshot.ok) {
                const { people, unassigned, unlisted = [] } = await snapshot.json() as LibrarySnapshot;
                const known = [...people.flatMap((person) => person.files), ...unassigned, ...unlisted];
                for (const candidate of known) {
                    if (candidate.status === "online_only" && candidate.location &&
                        await sameViewerOutput(candidate.location, requested)) {
                        return onlineOnlyProblem(requested);
                    }
                }
            } else {
                await snapshot.body?.cancel();
            }
        }
        const opened = await openLibraryViewer(
            requested, position, context, files, [], build, scopedPath,
            trackApproved ? [...new Set([...approved, requested])] : [...approved],
        );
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
