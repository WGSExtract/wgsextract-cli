import { execFile } from "node:child_process";
import { constants } from "node:fs";
import { open, realpath, type FileHandle } from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";
import { errnoCode } from "./errors.js";

const execFileAsync = promisify(execFile);

function windowsPowerShellPath(): string {
    return path.join(
        process.env.SystemRoot ?? "C:\\Windows",
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    );
}

// A PSModulePath inherited from PowerShell 7 makes Windows PowerShell 5.1 load incompatible modules.
function windowsPowerShellEnv(filePath: string): NodeJS.ProcessEnv {
    const cleaned = Object.fromEntries(
        Object.entries(process.env).filter(([key]) => key.toLowerCase() !== "psmodulepath"),
    );
    return { ...cleaned, WGSE_CLOUD_CHECK_PATH: filePath };
}

export const WINDOWS_FILE_ATTRIBUTE_DIRECTORY = 0x10;
export const WINDOWS_FILE_ATTRIBUTE_OFFLINE = 0x1000;
export const WINDOWS_FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000;
export const WINDOWS_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000;
export const WINDOWS_CLOUD_OFFLINE_MASK =
    WINDOWS_FILE_ATTRIBUTE_OFFLINE |
    WINDOWS_FILE_ATTRIBUTE_RECALL_ON_OPEN |
    WINDOWS_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS;

export type CloudOfflineChecker = (filePath: string, signal?: AbortSignal) => Promise<boolean>;
export type FileOpener = (filePath: string, flags: number) => Promise<FileHandle>;

export interface OnlineOnlyCheckOptions {
    signal?: AbortSignal | undefined;
    checkOnlineOnly?: CloudOfflineChecker | undefined;
}

export interface NoRecallOpenOptions extends OnlineOnlyCheckOptions {
    openFile?: FileOpener | undefined;
}

export interface ViewerOnlineOnlyOptions {
    allowOnlineOnly?: boolean | undefined;
    checkOnlineOnly?: CloudOfflineChecker | undefined;
}

export class OnlineOnlyFileError extends Error {
    readonly filePath: string;

    constructor(filePath: string, cause?: unknown) {
        super(
            `Make ${path.basename(filePath)} available on this device first.`,
            cause === undefined ? undefined : { cause },
        );
        this.name = "OnlineOnlyFileError";
        this.filePath = filePath;
    }
}

export function isDatalessReadRefused(error: unknown): boolean {
    return errnoCode(error) === "EDEADLK";
}

export function isCloudOfflineAttributes(attributes: number): boolean {
    return (
        Number.isInteger(attributes) &&
        attributes >= 0 &&
        (attributes & WINDOWS_FILE_ATTRIBUTE_DIRECTORY) === 0 &&
        (attributes & WINDOWS_CLOUD_OFFLINE_MASK) !== 0
    );
}

let testChecker: CloudOfflineChecker | undefined;
let testOpener: FileOpener | undefined;

export function setCloudOfflineCheckerForTest(checker: CloudOfflineChecker | undefined): void {
    testChecker = checker;
}

export function setNoRecallOpenerForTest(opener: FileOpener | undefined): void {
    testOpener = opener;
}

// Darwin's SF_DATALESS flag (sys/stat.h); compression alone is not dataless.
const macDatalessFlag = 0x40000000;

async function isMacOnlineOnlyPath(filePath: string, signal?: AbortSignal): Promise<boolean> {
    try {
        // BSD stat uses pathname metadata only. -L checks the target of a symlink.
        const { stdout } = await execFileAsync(
            "/usr/bin/stat", ["-L", "-f", "%Xf %HT", path.resolve(filePath)],
            { timeout: 3_000, signal, encoding: "utf8", maxBuffer: 1024, env: { ...process.env, LC_ALL: "C" } },
        );
        const match = /^([0-9a-f]{1,8}) (.+)$/i.exec(stdout.trim());
        if (!match) return true;
        const [, flags, type] = match;
        return type === "Regular File" && (Number.parseInt(flags ?? "0", 16) & macDatalessFlag) !== 0;
    } catch (error) {
        if (signal?.aborted) throw error;
        // A failed probe must not fall through to opening the file.
        return true;
    }
}

/** Cache macOS metadata probes only within one request, not across viewer sessions. */
export function requestOnlineOnlyChecker(checkOnlineOnly?: CloudOfflineChecker): CloudOfflineChecker {
    const check: CloudOfflineChecker = (filePath, signal) => isOnlineOnlyPath(filePath, { signal, checkOnlineOnly });
    if (process.platform !== "darwin") return check;
    const results = new Map<string, Promise<boolean>>();
    return (filePath, signal) => {
        signal?.throwIfAborted();
        let result = results.get(filePath);
        if (!result) {
            result = check(filePath, signal);
            results.set(filePath, result);
        }
        return result;
    };
}

/** Inspect cloud-offline metadata without opening or hydrating the file. */
export async function isOnlineOnlyPath(
    filePath: string,
    options?: OnlineOnlyCheckOptions,
): Promise<boolean> {
    const checker = options?.checkOnlineOnly ?? testChecker;
    if (checker) return checker(filePath, options?.signal);
    if (process.platform === "darwin") return isMacOnlineOnlyPath(filePath, options?.signal);
    if (process.platform !== "win32") return false;
    // Win32 GetFileAttributesExW reads only directory metadata, without OneDrive recall.
    // Resolve symlinks first so we inspect the target's attributes, not the link's.
    const targetPath = await realpath(filePath).catch(() => filePath);
    const script = [
        "$ErrorActionPreference = 'Stop'",
        "try {",
        "  [Console]::Write([int][System.IO.File]::GetAttributes($env:WGSE_CLOUD_CHECK_PATH))",
        "} catch [System.IO.FileNotFoundException], [System.IO.DirectoryNotFoundException] {",
        "  [Console]::Write('-1')",
        "}",
    ].join("\n");
    try {
        const { stdout } = await execFileAsync(
            windowsPowerShellPath(),
            ["-NoLogo", "-NoProfile", "-NonInteractive", "-InputFormat", "None", "-Command", script],
            {
                env: windowsPowerShellEnv(targetPath),
                timeout: 10_000,
                signal: options?.signal,
                windowsHide: true,
                encoding: "utf8",
            },
        );
        const trimmed = stdout.trim();
        if (trimmed === "-1") return false;
        if (!/^\d+$/.test(trimmed)) return true;
        return isCloudOfflineAttributes(Number(trimmed));
    } catch (error) {
        if (options?.signal?.aborted) throw error;
        // Fail closed on Windows so an unreadable attribute probe never triggers a silent download.
        return true;
    }
}

/**
 * Resolve symlink targets, refuse online-only files, and open the target once
 * without following a swapped symlink or blocking on a FIFO.
 */
export async function openNoRecallRead(
    filePath: string,
    options?: NoRecallOpenOptions,
): Promise<{ handle: FileHandle; targetPath: string }> {
    const targetPath = await realpath(filePath);
    options?.signal?.throwIfAborted();
    if (await isOnlineOnlyPath(targetPath, options)) {
        throw new OnlineOnlyFileError(targetPath);
    }
    options?.signal?.throwIfAborted();
    const flags = constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0) | (constants.O_NONBLOCK ?? 0);
    const opener = options?.openFile ?? testOpener ?? open;
    try {
        const handle = await opener(targetPath, flags);
        return { handle, targetPath };
    } catch (error) {
        if (isDatalessReadRefused(error)) {
            throw new OnlineOnlyFileError(targetPath, error);
        }
        throw error;
    }
}
