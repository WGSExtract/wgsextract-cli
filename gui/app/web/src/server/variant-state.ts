import { open, type FileHandle } from "node:fs/promises";
import { constants, gunzipSync } from "node:zlib";
import { bgzfBlockSize, isRegularFile } from "./alignment-state.js";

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

/**
 * Whether a VCF.gz or BCF is BGZF compressed: its first gzip member carries
 * the BC extra field. A plain-gzip VCF (as lab vendors often deliver) or an
 * uncompressed one is not, and most tools refuse it until it is.
 */
export async function isBgzfVariantFile(resolvedPath: string): Promise<boolean> {
    if (!variantFileKind(resolvedPath)) {
        return false;
    }
    let handle: FileHandle | undefined;
    try {
        handle = await open(resolvedPath, "r");
        const fixed = await readAt(handle, 0, 12);
        if (!fixed || fixed[0] !== 0x1f || fixed[1] !== 0x8b || (fixed[3]! & 4) === 0) {
            return false;
        }
        const extra = await readAt(handle, 12, fixed.readUInt16LE(10));
        return extra !== null && bgzfBlockSize(extra) !== null;
    } catch {
        return false;
    } finally {
        await handle?.close();
    }
}

/**
 * Whether a VCF is a gVCF, decided as the CLI's `is_gvcf` does: header lines
 * declaring reference evidence, else reference blocks among its first records
 * (a symbolic reference ALT, or ALT "." with an END). A BCF's records are
 * binary, so only its header counts. Unreadable says no.
 */
export async function isGvcfFile(resolvedPath: string): Promise<boolean> {
    const kind = variantFileKind(resolvedPath);
    if (!kind) {
        return false;
    }
    try {
        const text = await readVariantText(resolvedPath, kind);
        return isGvcfText(text, kind !== "bcf");
    } catch {
        return false;
    }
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

async function readVariantText(filePath: string, kind: "vcf" | "bgzf" | "bcf"): Promise<string> {
    const handle = await open(filePath, "r");
    try {
        const info = await handle.stat();
        if (!info.isFile()) {
            return "";
        }
        if (kind === "vcf") {
            const length = Math.min(info.size, maxTextBytes);
            const buffer = Buffer.alloc(length);
            const { bytesRead } = await handle.read(buffer, 0, length, 0);
            return buffer.toString("utf8", 0, bytesRead);
        }
        let data = await readBgzfPrefix(handle, info.size);
        if (data.length === 0 && kind === "bgzf") {
            data = await readGzipPrefix(handle, info.size);
        }
        if (kind === "bcf") {
            // "BCF" 2 2, then the header text's length and the text.
            if (data.length < 9 || data.toString("latin1", 0, 3) !== "BCF") {
                return "";
            }
            const length = data.readUInt32LE(5);
            return data.toString("utf8", 9, Math.min(9 + length, data.length));
        }
        return data.toString("utf8");
    } finally {
        await handle.close();
    }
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
