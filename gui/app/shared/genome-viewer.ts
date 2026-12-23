import type { ViewerGenes } from "./viewer-genes.js";
import type { ViewerCytobands } from "./viewer-cytobands.js";

export type ViewerProblem = "referenceMissing" | "referenceIndexMissing" | "referenceCompressedIndexMissing" | "tracksMissing" | "indexMissing" | "unsupportedFile" | "ambiguousFile" | "invalidLocus" | "locusNotFound" | "trackCompression" | "trackContigs" | "trackInvalid" | "trackTooLarge" | "trackLimit" | "trackMissing" | "trackOnlineOnly" | "trackUnsupported" | "trackIndexMissing" | "geneNotFound" | "geneSearchUnavailable" | "rsidNotFound" | "rsidSearchUnavailable" | "rsidIndexInvalid";

export interface ViewerRsidNotice {
    code: string;
    fileName: string;
    build: string;
}

export interface ViewerRsidStatus {
    available: boolean;
    fileName: string;
    build?: string;
    notices?: ViewerRsidNotice[];
}

export class ViewerFileError extends Error {
    constructor(readonly code: ViewerProblem, readonly fileName = "") {
        super(code);
    }
}

export interface LocalTrack<Source = File> {
    name: string;
    type: "alignment" | "variant" | "annotation" | "wig" | "cfasta";
    format: "bam" | "cram" | "vcf" | "bed" | "bedgraph" | "bigwig" | "rsid-tab" | "pharmgkb-tsv" | "cfasta" | "bfa";
    url: Source;
    indexURL?: Source;
    compressedIndexURL?: Source;
    headers?: Record<string, string>;
    indexed: boolean;
    referenceLengths?: Record<string, number>;
}

/** Installed RefSeq transcript and exon models: an indexed BED12, or notices naming the command that installs it. */
export interface ViewerTranscripts<Source = File> {
    url?: Source;
    indexURL?: Source;
    headers?: Record<string, string>;
    notices: { code: string; fileName: string; command: string }[];
}

export interface LocalViewerFiles<Source = File> {
    reference: { id: string; name: string; fastaURL: Source; indexURL: Source; compressedIndexURL?: Source; headers?: Record<string, string>; wholeGenomeView: false };
    tracks: LocalTrack<Source>[];
    genes?: ViewerGenes;
    cytobands?: ViewerCytobands;
    transcripts?: ViewerTranscripts<Source>;
    rsids?: ViewerRsidStatus;
}

export interface LibraryViewerSession {
    id: string;
    files: LocalViewerFiles<string>;
    locus: string;
}

/** A scoped viewer can combine a local grant with explicitly chosen browser files. */
export interface ViewerPresentation {
    id?: string;
    files: LocalViewerFiles<File | string>;
    locus: string;
}

function trackName(file: File) {
    return file.name.replace(/[&<>"']/g, (character) => `&#${character.charCodeAt(0)};`);
}

/** Overlays chosen by the user never become server paths or URLs. */
export function localViewerOverlays(trackFiles: File[]): LocalTrack[] {
    const files = uniqueFiles(trackFiles);
    const tracks: LocalTrack[] = [];
    for (const [name, file] of files) {
        if (/\.(tbi|csi)$/.test(name)) continue;
        const format = /\.(bw|bigwig)$/.test(name) ? "bigwig" : name.endsWith(".bed") ? "bed" :
            name.endsWith(".bedgraph") ? "bedgraph" : name.endsWith(".bed.gz") ? "bed" : undefined;
        if (!format) throw new ViewerFileError("trackUnsupported", file.name);
        const indexURL = name.endsWith(".gz") ? (files.get(`${name}.tbi`) ?? files.get(`${name}.csi`)) : undefined;
        if (name.endsWith(".gz") && !indexURL) throw new ViewerFileError("trackIndexMissing", file.name);
        // A non-indexed text track is read whole by IGV, unlike slices of binary or indexed tracks.
        if (!indexURL && format !== "bigwig" && file.size > 8 * 1024 * 1024) {
            throw new ViewerFileError("trackTooLarge", file.name);
        }
        tracks.push({
            name: trackName(file), type: format === "bed" ? "annotation" : "wig", format, url: file,
            ...(indexURL ? { indexURL } : {}), indexed: !!indexURL || format === "bigwig",
        });
    }
    if (tracks.length > 16) throw new ViewerFileError("trackLimit");
    return tracks;
}

/** Only explicit File objects reach igv: no inferred URLs, remote lookups, or whole-file reads. */
export function localViewerFiles(referenceFiles: File[], trackFiles: File[], overlayFiles: File[] = [], allowReferenceOnly = false): LocalViewerFiles {
    const references = uniqueFiles(referenceFiles);
    const fasta = referenceFiles.filter((file) => /\.(fa|fasta|fna)(\.gz)?$/i.test(file.name));
    const reference = fasta[0];
    if (!reference) {
        throw new ViewerFileError("referenceMissing");
    }
    if (fasta.length !== 1) {
        throw new ViewerFileError("ambiguousFile");
    }
    const fai = references.get(`${reference.name.toLowerCase()}.fai`);
    if (!fai) {
        throw new ViewerFileError("referenceIndexMissing", reference.name);
    }
    const compressedIndexURL = references.get(`${reference.name.toLowerCase()}.gzi`);
    if (/\.gz$/i.test(reference.name) && !compressedIndexURL) {
        throw new ViewerFileError("referenceCompressedIndexMissing", reference.name);
    }
    const files = uniqueFiles(trackFiles);
    const tracks: LocalTrack[] = [];
    for (const file of trackFiles) {
        const name = file.name.toLowerCase();
        if (/\.(bai|csi|crai|tbi)$/.test(name)) {
            continue;
        }
        const format = name.endsWith(".bam") ? "bam" : name.endsWith(".cram") ? "cram" : /\.(g\.?vcf|vcf)\.(gz|bgz)$/.test(name) ? "vcf" : null;
        if (!format) {
            throw new ViewerFileError("unsupportedFile", file.name);
        }
        const indexNames = format === "bam"
            ? [`${name}.bai`, name.replace(/\.bam$/, ".bai"), `${name}.csi`]
            : format === "cram"
                ? [`${name}.crai`, name.replace(/\.cram$/, ".crai")]
                : [`${name}.tbi`, `${name}.csi`];
        const indexURL = indexNames.map((candidate) => files.get(candidate)).find((candidate) => candidate !== undefined);
        if (!indexURL) {
            throw new ViewerFileError("indexMissing", file.name);
        }
        tracks.push({
            name: trackName(file),
            format,
            type: format === "vcf" ? "variant" : "alignment",
            url: file,
            indexURL,
            indexed: true,
        });
    }
    tracks.push(...localViewerOverlays(overlayFiles));
    if (!tracks.length && !allowReferenceOnly) {
        throw new ViewerFileError("tracksMissing");
    }
    return {
        reference: { id: "local", name: reference.name, fastaURL: reference, indexURL: fai, ...(/\.gz$/i.test(reference.name) && compressedIndexURL ? { compressedIndexURL } : {}), wholeGenomeView: false },
        tracks,
    };
}

function uniqueFiles(files: File[]): Map<string, File> {
    const result = new Map<string, File>();
    for (const file of files) {
        const key = file.name.toLowerCase();
        if (result.has(key)) {
            throw new ViewerFileError("ambiguousFile", file.name);
        }
        result.set(key, file);
    }
    return result;
}

/** Coordinate-only navigation deliberately never falls back to igv's public gene/rsID search. */
export function localViewerLocus(value: string): string {
    const match = /^([A-Za-z0-9_.-]+):([\d,]+)-([\d,]+)$/.exec(value.trim());
    const start = Number(match?.[2]?.replaceAll(",", ""));
    const end = Number(match?.[3]?.replaceAll(",", ""));
    if (!match || !Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1 || end < start) {
        throw new ViewerFileError("invalidLocus");
    }
    return `${match[1]}:${start}-${end}`;
}

export interface ViewerNavigationCopy {
    labelKey: "navigationCoordsOnly" | "navigation" | "navigationWithRsidOnly" | "navigationWithRsid";
    helpKey: "navigationHelpCoordsOnly" | "geneHelp" | "navigationHelpWithRsidOnly" | "navigationHelpWithRsid";
    placeholder: string;
}

/** Selects the navigation label, help text, and placeholder matching the locally loaded search indexes. */
export function viewerNavigationCopy(genesAvailable: boolean, rsidSearchAvailable: boolean): ViewerNavigationCopy {
    if (genesAvailable && rsidSearchAvailable) {
        return { labelKey: "navigationWithRsid", helpKey: "navigationHelpWithRsid", placeholder: "chr1:1000-2000, APOE, rs429358" };
    }
    if (genesAvailable) {
        return { labelKey: "navigation", helpKey: "geneHelp", placeholder: "chr1:1000-2000, APOE" };
    }
    if (rsidSearchAvailable) {
        return { labelKey: "navigationWithRsidOnly", helpKey: "navigationHelpWithRsidOnly", placeholder: "chr1:1000-2000, rs429358" };
    }
    return { labelKey: "navigationCoordsOnly", helpKey: "navigationHelpCoordsOnly", placeholder: "chr1:1000-2000" };
}

/** Both desktop API adapters preserve the server's code, directly or in body. */
export function viewerRequestProblem(error: unknown, fallback: string): { problem: string } {
    if (error && typeof error === "object") {
        const body = "body" in error ? error.body : error;
        if (body && typeof body === "object" && "code" in body && body.code === "setup_required") {
            return { problem: "setupRequired" };
        }
    }
    return { problem: fallback };
}
