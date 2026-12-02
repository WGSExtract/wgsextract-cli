import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { chmod, mkdir, mkdtemp, open, readdir, rename, rm, writeFile, type FileHandle } from "node:fs/promises";
import path from "node:path";
import { gunzipSync, inflateRawSync } from "node:zlib";
import { assertPrivateDirectory, defaultBundleCache, pathInfo, prepareBundleCache } from "./bundle-cache-directory.js";
import { isErrnoCode } from "./errors.js";

export type BundleArchiveFormat = "zip" | "tar" | "tgz" | "gzipManifest";

interface ArchiveEntry {
    name: string;
    directory: boolean;
    mode: number;
    data: (remainingBytes: number) => Buffer;
}

/** What a bundle picker offers: a bundle's manifest.json or any archive `bundleArchiveFormat` reads. */
export const BUNDLE_FILE_EXTENSIONS = ["json", "zip", "tar", "tgz", "gz", "gzip"] as const;

const COMPLETE_MARKER = ".wgsextract-gui-extracted";
const MAX_ARCHIVE_BYTES = 64 * 1024 * 1024;
const MAX_ARCHIVE_ENTRIES = 4096;
/** Folders archivers add beside the bundle that never hold bundle content. */
const IGNORED_ROOT_ENTRIES = new Set([COMPLETE_MARKER, "__MACOSX"]);

export function bundleArchiveFormat(filePath: string): BundleArchiveFormat | null {
    const name = path.basename(filePath).toLowerCase();
    if (name.endsWith(".zip")) return "zip";
    if (name.endsWith(".tar")) return "tar";
    if (name.endsWith(".tar.gz") || name.endsWith(".tgz") || name.endsWith(".tar.gzip")) return "tgz";
    if (name.endsWith(".gz") || name.endsWith(".gzip")) return "gzipManifest";
    return null;
}

/**
 * Extracts a bundle archive into a cache folder keyed by the archive's format and contents,
 * and returns the folder holding manifest.json (the archive root, or its single top-level folder).
 */
export async function extractBundleArchive(
    archivePath: string,
    format: BundleArchiveFormat,
    cacheRoot = defaultBundleCache(),
): Promise<string> {
    const archive = await open(archivePath, constants.O_RDONLY | (constants.O_NONBLOCK ?? 0));
    try {
        const info = await archive.stat();
        if (!info.isFile()) {
            throw new Error(`Bundle archive is not a regular file: ${archivePath}`);
        }
        checkArchiveSize(info.size);
        const buffer = await readArchive(archive, info.size);
        const key = createHash("sha256").update(format).update(buffer).digest("hex");
        const { cache, destination } = await prepareBundleCache(cacheRoot, key, MAX_ARCHIVE_ENTRIES + 1);
        return await readCachedBundle(destination, archivePath) ??
            await publishBundle(cache, destination, archivePath, archiveEntries(buffer, format));
    }
    finally {
        await archive.close();
    }
}

async function readArchive(archive: FileHandle, size: number): Promise<Buffer> {
    const buffer = Buffer.alloc(size + 1);
    let offset = 0;
    while (offset < buffer.length) {
        const { bytesRead } = await archive.read(buffer, offset, buffer.length - offset);
        if (bytesRead === 0) break;
        offset += bytesRead;
    }
    checkArchiveSize(offset);
    if (offset !== size) {
        throw new Error("Bundle archive changed size while being read.");
    }
    return buffer.subarray(0, size);
}

async function readCachedBundle(destination: string, archivePath: string): Promise<string | undefined> {
    const info = await pathInfo(destination);
    if (!info) return undefined;
    assertPrivateDirectory(destination, info);
    if (!(await pathInfo(path.join(destination, COMPLETE_MARKER)))?.isFile()) {
        throw new Error(`Bundle cache directory has no valid completion marker: ${destination}`);
    }
    return manifestRoot(destination, archivePath);
}

async function publishBundle(cache: string, destination: string, archivePath: string, entries: ArchiveEntry[]): Promise<string> {
    const staging = await mkdtemp(path.join(cache, ".partial-"));
    try {
        await writeEntries(staging, entries);
        const root = await manifestRoot(staging, archivePath);
        await writeFile(path.join(staging, COMPLETE_MARKER), "", { flag: "wx" });
        try {
            await rename(staging, destination);
        }
        catch (error) {
            if (isErrnoCode(error, "EEXIST", "ENOTEMPTY", "EPERM")) {
                const cached = await readCachedBundle(destination, archivePath);
                if (cached) return cached;
            }
            throw error;
        }
        return path.join(destination, path.relative(staging, root));
    }
    finally {
        await rm(staging, { recursive: true, force: true });
    }
}

function checkArchiveSize(bytes: number) {
    if (bytes > MAX_ARCHIVE_BYTES) {
        throw new Error(`Bundle archive exceeds the ${MAX_ARCHIVE_BYTES / (1024 * 1024)} MiB size limit.`);
    }
}

function checkEntryCount(count: number) {
    if (count > MAX_ARCHIVE_ENTRIES) {
        throw new Error(`Bundle archive has too many entries (maximum ${MAX_ARCHIVE_ENTRIES}).`);
    }
}

function archiveEntries(buffer: Buffer, format: BundleArchiveFormat): ArchiveEntry[] {
    switch (format) {
        case "zip":
            return zipEntries(buffer);
        case "tar":
            return tarEntries(buffer);
        case "tgz":
            return tarEntries(gunzipSync(buffer, { maxOutputLength: MAX_ARCHIVE_BYTES }));
        case "gzipManifest": {
            const manifest = gunzipSync(buffer, { maxOutputLength: MAX_ARCHIVE_BYTES });
            return [{ name: "manifest.json", directory: false, mode: 0o644, data: () => manifest }];
        }
    }
}

async function writeEntries(destination: string, entries: ArchiveEntry[]): Promise<void> {
    let bytes = 0;
    const paths = new Set([destination]);
    for (const entry of entries) {
        const target = safeEntryPath(destination, entry.name);
        if (target == null) {
            continue;
        }
        for (let current = target; !paths.has(current); current = path.dirname(current)) {
            paths.add(current);
            checkEntryCount(paths.size - 1);
        }
        if (entry.directory) {
            await mkdir(target, { recursive: true });
            continue;
        }
        const data = entry.data(MAX_ARCHIVE_BYTES - bytes);
        bytes += data.length;
        checkArchiveSize(bytes);
        await mkdir(path.dirname(target), { recursive: true });
        await writeFile(target, data);
        if (process.platform !== "win32" && entry.mode & 0o111) {
            await chmod(target, 0o755);
        }
    }
}

/** Resolves an archive entry inside the destination, rejecting absolute paths and `..` escapes. */
export function safeEntryPath(destination: string, name: string): string | null {
    const normalized = name.replaceAll("\\", "/").replace(/^\.\/+/, "");
    if (!normalized || normalized === ".") {
        return null;
    }
    if (normalized.startsWith("/") || /^[A-Za-z]:/.test(normalized) || normalized.split("/").includes("..")) {
        throw new Error(`Bundle archive entry escapes the bundle: ${name}`);
    }
    return path.join(destination, ...normalized.split("/").filter(Boolean));
}

async function manifestRoot(destination: string, archivePath: string): Promise<string> {
    if ((await pathInfo(path.join(destination, "manifest.json")))?.isFile()) {
        return destination;
    }
    const children = (await readdir(destination, { withFileTypes: true })).filter((child) => !IGNORED_ROOT_ENTRIES.has(child.name) && !child.name.startsWith("."));
    const [onlyChild] = children;
    if (children.length === 1 && onlyChild?.isDirectory() &&
        (await pathInfo(path.join(destination, onlyChild.name, "manifest.json")))?.isFile()) {
        return path.join(destination, onlyChild.name);
    }
    throw new Error(`Bundle archive has no manifest.json at its root or in a single top-level folder: ${archivePath}`);
}

function tarEntries(buffer: Buffer): ArchiveEntry[] {
    const entries: ArchiveEntry[] = [];
    let offset = 0;
    let count = 0;
    let longName: string | null = null;
    let paxPath: string | null = null;
    while (offset + 512 <= buffer.length) {
        const header = buffer.subarray(offset, offset + 512);
        if (header.every((byte) => byte === 0)) {
            break;
        }
        checkEntryCount(++count);
        const size = parseOctal(header.subarray(124, 136));
        const type = String.fromCharCode(header[156] ?? 0);
        const dataStart = offset + 512;
        if (!Number.isSafeInteger(size) || size < 0 || dataStart + size > buffer.length) {
            throw new Error("Bundle archive is truncated: a TAR entry is shorter than its header declares.");
        }
        const data = buffer.subarray(dataStart, dataStart + size);
        offset = dataStart + Math.ceil(size / 512) * 512;

        if (type === "L") {
            longName = cString(data);
            continue;
        }
        if (type === "x") {
            paxPath = paxValue(data, "path") ?? paxPath;
            continue;
        }
        if (type === "g") {
            continue;
        }
        const prefix = cString(header.subarray(345, 500));
        const headerName = cString(header.subarray(0, 100));
        const name = longName ?? paxPath ?? (prefix ? `${prefix}/${headerName}` : headerName);
        longName = null;
        paxPath = null;
        if (type === "5") {
            entries.push({ name, directory: true, mode: 0o755, data: () => Buffer.alloc(0) });
        }
        else if (type === "0" || type === "\0" || type === "7") {
            entries.push({ name, directory: false, mode: parseOctal(header.subarray(100, 108)), data: () => data });
        }
        // Links and device entries are skipped: bundles ship plain files.
    }
    return entries;
}

function zipEntries(buffer: Buffer): ArchiveEntry[] {
    const end = findEndOfCentralDirectory(buffer);
    const count = buffer.readUInt16LE(end + 10);
    let offset = buffer.readUInt32LE(end + 16);
    if (offset === 0xffffffff || count === 0xffff) {
        throw new Error("ZIP64 bundle archives are not supported.");
    }
    checkEntryCount(count);
    const entries: ArchiveEntry[] = [];
    for (let index = 0; index < count; index++) {
        if (buffer.readUInt32LE(offset) !== 0x02014b50) {
            throw new Error("Bundle archive has a corrupt ZIP central directory.");
        }
        const method = buffer.readUInt16LE(offset + 10);
        const compressedSize = buffer.readUInt32LE(offset + 20);
        const nameLength = buffer.readUInt16LE(offset + 28);
        const extraLength = buffer.readUInt16LE(offset + 30);
        const commentLength = buffer.readUInt16LE(offset + 32);
        const externalAttributes = buffer.readUInt32LE(offset + 38);
        const localOffset = buffer.readUInt32LE(offset + 42);
        const name = buffer.subarray(offset + 46, offset + 46 + nameLength).toString("utf8");
        offset += 46 + nameLength + extraLength + commentLength;

        const directory = name.endsWith("/");
        entries.push({
            name,
            directory,
            mode: (externalAttributes >>> 16) & 0o777,
            data: (remainingBytes) => zipEntryData(buffer, localOffset, compressedSize, method, name, remainingBytes),
        });
    }
    return entries;
}

function zipEntryData(buffer: Buffer, localOffset: number, compressedSize: number, method: number, name: string, remainingBytes: number): Buffer {
    if (buffer.readUInt32LE(localOffset) !== 0x04034b50) {
        throw new Error(`Bundle archive has a corrupt ZIP entry: ${name}`);
    }
    const dataStart = localOffset + 30 + buffer.readUInt16LE(localOffset + 26) + buffer.readUInt16LE(localOffset + 28);
    const compressed = buffer.subarray(dataStart, dataStart + compressedSize);
    if (method === 0) return compressed;
    if (method === 8) return inflateRawSync(compressed, { maxOutputLength: Math.max(1, remainingBytes) });
    throw new Error(`Unsupported ZIP compression method ${method} for ${name}.`);
}

function findEndOfCentralDirectory(buffer: Buffer): number {
    if (buffer.length < 22) {
        throw new Error("Bundle archive is not a valid ZIP file.");
    }
    const earliest = Math.max(0, buffer.length - 0xffff - 22);
    for (let offset = buffer.length - 22; offset >= earliest; offset--) {
        if (buffer.readUInt32LE(offset) === 0x06054b50) {
            return offset;
        }
    }
    throw new Error("Bundle archive is not a valid ZIP file.");
}

function parseOctal(field: Buffer): number {
    const text = cString(field).trim();
    return text ? Number.parseInt(text, 8) : 0;
}

function cString(field: Buffer): string {
    const end = field.indexOf(0);
    return field.subarray(0, end === -1 ? field.length : end).toString("utf8");
}

function paxValue(data: Buffer, key: string): string | null {
    for (const record of data.toString("utf8").split("\n")) {
        const match = /^\d+ ([^=]+)=(.*)$/.exec(record);
        if (match?.[1] === key) {
            return match[2] ?? null;
        }
    }
    return null;
}
