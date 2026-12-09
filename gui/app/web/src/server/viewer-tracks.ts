import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import { type LocalTrack, ViewerFileError } from "../../../shared/genome-viewer.js";
import { isOnlineOnlyPath, type ViewerOnlineOnlyOptions } from "./cloud-offline.js";
import { errnoCode } from "./errors.js";
import { expandWorkspaceToken } from "./paths.js";
import { isMissingViewerPath, localViewerPath } from "./viewer-files.js";
import { validateViewerTrack } from "./viewer-track-metadata.js";

export async function supplementalViewerTracks(
    paths: string[],
    fasta: string,
    bundleRoot: string,
    options?: ViewerOnlineOnlyOptions,
): Promise<LocalTrack<string>[]> {
    if (!paths.length) return [];
    const reference = new Map((await readFile(`${fasta}.fai`, "utf8")).trim().split(/\r?\n/).map((line): [string, number] => {
        const columns = line.split("\t");
        return [columns[0] ?? "", Number(columns[1])];
    }));
    const tracks: LocalTrack<string>[] = [];
    for (const requested of paths) {
        const file = expandWorkspaceToken(requested, bundleRoot);
        const name = path.basename(file);
        let canonical: string;
        try {
            canonical = await localViewerPath(file);
        } catch (error) {
            if (isMissingViewerPath(error)) throw new ViewerFileError("trackMissing", name);
            throw error;
        }
        if (
            !options?.allowOnlineOnly &&
            await isOnlineOnlyPath(canonical, { checkOnlineOnly: options?.checkOnlineOnly })
        ) {
            throw new ViewerFileError("trackOnlineOnly", name);
        }
        const lower = name.toLowerCase();
        const format = /\.(bw|bigwig)$/.test(lower) ? "bigwig" : /\.bed(\.gz)?$/.test(lower) ? "bed" : /\.bedgraph(\.gz)?$/.test(lower) ? "bedgraph" : undefined;
        if (!format) throw new ViewerFileError(/\.(gz|bgz|zip|bz2|xz)$/.test(lower) ? "trackCompression" : "trackUnsupported", name);
        let index: string | undefined;
        if (lower.endsWith(".gz")) {
            for (const candidate of [`${file}.tbi`, `${file}.csi`]) {
                try {
                    if ((await stat(candidate)).isFile()) {
                        index = candidate;
                        break;
                    }
                } catch (error) {
                    if (!["ENOENT", "ENOTDIR"].includes(errnoCode(error) ?? "")) throw error;
                }
            }
            if (!index) throw new ViewerFileError("trackIndexMissing", name);
            const canonicalIndex = await localViewerPath(index);
            if (
                !options?.allowOnlineOnly &&
                await isOnlineOnlyPath(canonicalIndex, { checkOnlineOnly: options?.checkOnlineOnly })
            ) {
                throw new ViewerFileError("trackOnlineOnly", path.basename(index));
            }
        }
        try {
            await validateViewerTrack(file, format, index, reference);
        } catch (error) {
            if (error instanceof ViewerFileError) throw new ViewerFileError(error.code, name);
            throw error;
        }
        tracks.push({
            name: name.replace(/[&<>"']/g, (character) => `&#${character.charCodeAt(0)};`),
            type: format === "bed" ? "annotation" : "wig", format, url: file,
            ...(index ? { indexURL: index } : {}), indexed: !!index || format === "bigwig",
            ...(format === "bedgraph" && index ? { referenceLengths: Object.fromEntries(reference) } : {}),
        });
    }
    return tracks;
}
