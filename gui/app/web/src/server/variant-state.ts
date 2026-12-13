import { type FileHandle } from "node:fs/promises";
import { constants, gunzipSync } from "node:zlib";
import { bgzfBlockSize, isRegularFile } from "./alignment-state.js";
import { isDatalessReadRefused, openNoRecallRead, OnlineOnlyFileError, type CloudOfflineChecker } from "./cloud-offline.js";

// Enough decompressed text for the header and the first records, where a
// gVCF's reference blocks start.
const maxTextBytes = 1024 * 1024;
const maxCompressedBytes = 4 * 1024 * 1024;
// Of a plain-gzip VCF, read without its end; VCF text compresses about tenfold.
const maxGzipPrefixBytes = 256 * 1024;
const gvcfSampleRecords = 1000;
const bgzfMaxBlockBytes = 65_536;
// The ALT of a reference block: GATK's <NON_REF>, bcftools' and DeepVariant's <*>, older <X>.
const symbolicReferenceAlts = new Set(["<*>", "<NON_REF>", "<X>"]);

/** The VCF (.vcf, .vcf.gz, .vcf.bgz) or BCF a path names, by its suffix. */
export function variantFileKind(resolvedPath: string): "vcf" | "bgzf" | "bcf" | null {
    const name = resolvedPath.toLowerCase();
    if (name.endsWith(".vcf") || name.endsWith(".gvcf")) {
        return "vcf";
    }
    if (name.endsWith(".vcf.gz") || name.endsWith(".vcf.bgz") || name.endsWith(".gvcf.gz")) {
        return "bgzf";
    }
    return name.endsWith(".bcf") ? "bcf" : null;
}

/** Whether a bgzipped VCF or a BCF has a .tbi or .csi index beside it. */
export async function isIndexedVariantFile(resolvedPath: string): Promise<boolean> {
    const kind = variantFileKind(resolvedPath);
    if (kind !== "bgzf" && kind !== "bcf") {
        return false;
    }
    const withoutLast = resolvedPath.slice(0, resolvedPath.lastIndexOf("."));
    const candidates = [".tbi", ".csi"].flatMap((suffix) => [`${resolvedPath}${suffix}`, `${withoutLast}${suffix}`]);
    return (await Promise.all(candidates.map((candidate) => isRegularFile(candidate)))).some(Boolean);
}

/** Inspect BGZF header magic from an already-opened guarded handle. */
export async function isBgzfVariantHandle(handle: FileHandle): Promise<boolean> {
    try {
        const fixed = await readAt(handle, 0, 12);
        if (!fixed || fixed[0] !== 0x1f || fixed[1] !== 0x8b || (fixed[3]! & 4) === 0) {
            return false;
        }
        const extra = await readAt(handle, 12, fixed.readUInt16LE(10));
        return extra !== null && bgzfBlockSize(extra) !== null;
    } catch (error) {
        if (error instanceof OnlineOnlyFileError || isDatalessReadRefused(error)) {
            throw error;
        }
        return false;
    }
}

/**
 * Whether a VCF.gz or BCF is BGZF compressed: its first gzip member carries
 * the BC extra field. A plain-gzip VCF (as lab vendors often deliver) or an
 * uncompressed one is not, and most tools refuse it until it is.
 */
export async function isBgzfVariantFile(
    resolvedPath: string,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<boolean> {
    if (!variantFileKind(resolvedPath)) {
        return false;
    }
    let handle: FileHandle | undefined;
    try {
        ({ handle } = await openNoRecallRead(resolvedPath, { checkOnlineOnly }));
        return await isBgzfVariantHandle(handle);
    } catch {
        return false;
    } finally {
        await handle?.close();
    }
}

/** Inspect whether an already-opened guarded variant file handle is a gVCF. */
export async function isGvcfHandle(
    handle: FileHandle,
    kind: "vcf" | "bgzf" | "bcf",
): Promise<boolean> {
    try {
        const data = await readVariantDataFromHandle(handle, kind);
        if (kind !== "bcf") {
            return isGvcfText(data.toString("utf8"));
        }
        return isGvcfText(bcfHeaderText(data), false) || bcfHasReferenceBlock(data);
    } catch (error) {
        if (error instanceof OnlineOnlyFileError || isDatalessReadRefused(error)) {
            throw error;
        }
        return false;
    }
}

/** Inspect both BGZF and gVCF state through one already-opened guarded handle. */
export async function variantStateFromHandle(
    handle: FileHandle,
    kind: "vcf" | "bgzf" | "bcf",
): Promise<{ isGvcf: boolean; isBgzf: boolean }> {
    const isGvcf = await isGvcfHandle(handle, kind);
    const isBgzf = await isBgzfVariantHandle(handle);
    return { isGvcf, isBgzf };
}

/**
 * Whether a VCF is a gVCF, decided as the CLI's `is_gvcf` does: header lines
 * declaring reference evidence, else reference blocks among its first records
 * (a symbolic reference ALT, or ALT "." with an END). A BCF's binary records
 * are decoded for the same test. Unreadable or online-only says no.
 */
export async function isGvcfFile(
    resolvedPath: string,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<boolean> {
    const kind = variantFileKind(resolvedPath);
    if (!kind) {
        return false;
    }
    let handle: FileHandle | undefined;
    try {
        ({ handle } = await openNoRecallRead(resolvedPath, { checkOnlineOnly }));
        return await isGvcfHandle(handle, kind);
    } catch {
        return false;
    } finally {
        await handle?.close();
    }
}

/** A BCF's header text: after "BCF" 2 2, its length, then the text. */
function bcfHeaderText(data: Buffer): string {
    if (data.length < 9 || data.toString("latin1", 0, 3) !== "BCF") {
        return "";
    }
    return data.toString("utf8", 9, Math.min(9 + data.readUInt32LE(5), data.length));
}

/** A BCF2 typed value at `offset`: its type, element count and byte span. */
function bcfTyped(data: Buffer, offset: number): { type: number; start: number; end: number } {
    const descriptor = data[offset]!;
    const type = descriptor & 0x0f;
    let count = descriptor >> 4;
    let start = offset + 1;
    if (count === 15) {
        const lengthType = data[start]! & 0x0f;
        start += 1;
        count = lengthType === 1 ? data.readInt8(start) : lengthType === 2 ? data.readInt16LE(start) : data.readInt32LE(start);
        start += lengthType === 1 ? 1 : lengthType === 2 ? 2 : 4;
    }
    const size = type === 1 || type === 7 ? 1 : type === 2 ? 2 : 4;
    return { type, start, end: start + count * size };
}

/**
 * Whether any of a BCF's first records (as far as `data` holds them) is a
 * reference block: an ALT that is only symbolic reference alleles, or no ALT
 * spanning more than its one base (its END).
 */
export function bcfHasReferenceBlock(data: Buffer): boolean {
    if (data.length < 9 || data.toString("latin1", 0, 3) !== "BCF") {
        return false;
    }
    let offset = 9 + data.readUInt32LE(5);
    for (let record = 0; record < gvcfSampleRecords && offset + 8 <= data.length; record++) {
        const sharedLength = data.readUInt32LE(offset);
        const individualLength = data.readUInt32LE(offset + 4);
        const shared = offset + 8;
        if (shared + sharedLength > data.length || sharedLength < 24) {
            break; // cut off at the end of what was read
        }
        // CHROM, POS, rlen, QUAL, n_allele << 16 | n_info, n_fmt << 24 | n_sample
        const span = data.readInt32LE(shared + 8);
        const alleleCount = data.readUInt32LE(shared + 16) >>> 16;
        let cursor = bcfTyped(data, shared + 24).end; // ID
        const alts: string[] = [];
        for (let index = 0; index < alleleCount; index++) {
            const allele = bcfTyped(data, cursor);
            if (index > 0) {
                alts.push(data.toString("latin1", allele.start, allele.end));
            }
            cursor = allele.end;
        }
        if (alts.length > 0 && alts.every((alt) => symbolicReferenceAlts.has(alt))) {
            return true;
        }
        if (alts.length === 0 && span > 1) {
            return true;
        }
        offset = shared + sharedLength + individualLength;
    }
    return false;
}

/** isGvcfFile's decision on the start of a VCF's text; `withRecords` false for a BCF. */
export function isGvcfText(text: string, withRecords = true): boolean {
    const lines = text.split(/\r?\n/);
    const header = lines.filter((line) => line.startsWith("##"));
    if (header.some((line) => line.startsWith("##wgseReferenceEvidence=") || line.startsWith("##GVCFBlock"))) {
        return true;
    }
    if (!withRecords) {
        return false;
    }
    const hasEnd = header.some((line) => line.startsWith("##INFO=<ID=END,"));
    const declaresSymbolic = [...symbolicReferenceAlts].some(
        (alt) => text.includes(alt) || header.some((line) => line.startsWith(`##ALT=<ID=${alt.slice(1, -1)},`)),
    );
    if (!hasEnd && !declaresSymbolic) {
        return false;
    }
    const records = lines.filter((line) => line && !line.startsWith("#")).slice(0, gvcfSampleRecords);
    return records.some((record) => {
        const fields = record.split("\t");
        if (fields.length < 8) {
            return false; // cut off at the end of the text read
        }
        const alts = fields[4]!.split(",");
        if (alts.some((alt) => symbolicReferenceAlts.has(alt))) {
            return true;
        }
        return fields[4] === "." && /(^|;)END=\d/.test(fields[7]!);
    });
}

/** The start of a variant file's content: text for a VCF, decompressed bytes for a BCF. */
async function readVariantDataFromHandle(handle: FileHandle, kind: "vcf" | "bgzf" | "bcf"): Promise<Buffer> {
    const info = await handle.stat();
    if (!info.isFile()) {
        return Buffer.alloc(0);
    }
    if (kind === "vcf") {
        const length = Math.min(info.size, maxTextBytes);
        const buffer = Buffer.alloc(length);
        const { bytesRead } = await handle.read(buffer, 0, length, 0);
        return buffer.subarray(0, bytesRead);
    }
    const data = await readBgzfPrefix(handle, info.size);
    return data.length === 0 && kind === "bgzf" ? await readGzipPrefix(handle, info.size) : data;
}

/** Up to maxTextBytes of a BGZF file's decompressed content, block by block. */
async function readBgzfPrefix(handle: FileHandle, fileSize: number): Promise<Buffer> {
    const chunks: Buffer[] = [];
    let total = 0;
    let offset = 0;
    while (offset + 18 <= fileSize && total < maxTextBytes && offset < maxCompressedBytes) {
        const fixed = await readAt(handle, offset, 12);
        if (!fixed || fixed[0] !== 0x1f || fixed[1] !== 0x8b || (fixed[3]! & 4) === 0) {
            break;
        }
        const extra = await readAt(handle, offset + 12, fixed.readUInt16LE(10));
        const blockSize = extra ? bgzfBlockSize(extra) : null;
        if (blockSize == null || offset + blockSize > fileSize) {
            break;
        }
        const block = await readAt(handle, offset, blockSize);
        if (!block) {
            break;
        }
        const data = gunzipSync(block, { maxOutputLength: bgzfMaxBlockBytes });
        chunks.push(data);
        total += data.length;
        offset += blockSize;
    }
    return Buffer.concat(chunks);
}

/** The start of a plain (not BGZF) gzip file's content, without its end. */
async function readGzipPrefix(handle: FileHandle, fileSize: number): Promise<Buffer> {
    const compressed = await readAt(handle, 0, Math.min(fileSize, maxGzipPrefixBytes));
    if (!compressed || compressed[0] !== 0x1f || compressed[1] !== 0x8b) {
        return Buffer.alloc(0);
    }
    try {
        // A sync flush decompresses what was read without needing the end.
        const data = gunzipSync(compressed, { finishFlush: constants.Z_SYNC_FLUSH, maxOutputLength: 16 * maxTextBytes });
        return data.subarray(0, maxTextBytes);
    } catch {
        return Buffer.alloc(0);
    }
}

async function readAt(handle: FileHandle, offset: number, length: number): Promise<Buffer | null> {
    const buffer = Buffer.alloc(length);
    const { bytesRead } = await handle.read(buffer, 0, length, offset);
    return bytesRead === length ? buffer : null;
}
