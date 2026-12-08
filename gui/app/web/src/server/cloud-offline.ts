import { execFile } from "node:child_process";
import path from "node:path";
import { promisify } from "node:util";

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

export interface OnlineOnlyCheckOptions {
    signal?: AbortSignal | undefined;
    checkOnlineOnly?: CloudOfflineChecker | undefined;
}

export interface ViewerOnlineOnlyOptions {
    allowOnlineOnly?: boolean | undefined;
    checkOnlineOnly?: CloudOfflineChecker | undefined;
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

export function setCloudOfflineCheckerForTest(checker: CloudOfflineChecker | undefined): void {
    testChecker = checker;
}

/**
 * Inspect Windows cloud-offline attributes without opening or hydrating the file.
 * Uses System.IO.File::GetAttributes (Win32 GetFileAttributesExW), which reads only
 * directory metadata and never triggers OneDrive Files On-Demand recall.
 * On POSIX, returns false unless a test checker is injected.
 */
export async function isOnlineOnlyPath(
    filePath: string,
    options?: OnlineOnlyCheckOptions,
): Promise<boolean> {
    const checker = options?.checkOnlineOnly ?? testChecker;
    if (checker) return checker(filePath, options?.signal);
    if (process.platform !== "win32") return false;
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
            ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            {
                env: windowsPowerShellEnv(filePath),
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
