import { execFile } from "node:child_process";
import { existsSync, statSync } from "node:fs";
import { request as httpRequest } from "node:http";
import { userInfo } from "node:os";
import path from "node:path";
import { BUNDLE_FILE_EXTENSIONS } from "./bundle-archive.js";
import { resolveUserPath } from "./paths.js";
import { apiTokenHeader } from "./request-guard.js";

/** `bundle` picks a bundle's manifest.json or a bundle archive; native dialogs cannot offer folders and files at once. */
export type PathPickerKind = "directory" | "file" | "bundle";

/** The Tauri shell's native file dialog listener, authenticated with the shared API token. */
export interface NativePickerEndpoint {
    port: number;
    token: string;
}

export interface PathPickerOptions {
    kind?: unknown;
    title?: unknown;
    defaultPath?: unknown;
    multiple?: unknown;
    bundleRoot?: string;
    nativePicker?: NativePickerEndpoint | undefined;
    localDesktop?: boolean;
    macPickerAvailable?: boolean | undefined;
    manualOnly?: boolean;
    signal?: AbortSignal;
}

export type PathPickResult =
    | { path: string; paths?: string[]; kind: PathPickerKind; cancelled: false }
    | { kind: PathPickerKind; cancelled: true };

export type PathPickerOffer = { kind: PathPickerKind; picker: "browse" | "manual" };

export const macOSPickerScript = `
on run argv
  set pickerKind to item 1 of argv
  set dialogTitle to item 2 of argv
  set defaultPath to item 3 of argv
  set allowMultiple to "false"
  if (count of argv) > 3 then set allowMultiple to item 4 of argv
  set fileTypes to {}
  if (count of argv) > 4 then set fileTypes to items 5 thru -1 of argv

  activate

  if pickerKind is "file" and allowMultiple is "true" then
    if defaultPath is not "" then
      set defaultLocation to POSIX file defaultPath as alias
      if fileTypes is not {} then
        set chosenItems to choose file with prompt dialogTitle default location defaultLocation of type fileTypes with multiple selections allowed
      else
        set chosenItems to choose file with prompt dialogTitle default location defaultLocation with multiple selections allowed
      end if
    else
      if fileTypes is not {} then
        set chosenItems to choose file with prompt dialogTitle of type fileTypes with multiple selections allowed
      else
        set chosenItems to choose file with prompt dialogTitle with multiple selections allowed
      end if
    end if
    set outputLines to {}
    repeat with anItem in chosenItems
      set end of outputLines to POSIX path of anItem
    end repeat
    set AppleScript's text item delimiters to linefeed
    return outputLines as text
  end if

  if defaultPath is not "" then
    set defaultLocation to POSIX file defaultPath as alias
    if pickerKind is "directory" then
      set chosenItem to choose folder with prompt dialogTitle default location defaultLocation
    else if fileTypes is not {} then
      set chosenItem to choose file with prompt dialogTitle default location defaultLocation of type fileTypes
    else
      set chosenItem to choose file with prompt dialogTitle default location defaultLocation
    end if
  else
    if pickerKind is "directory" then
      set chosenItem to choose folder with prompt dialogTitle
    else if fileTypes is not {} then
      set chosenItem to choose file with prompt dialogTitle of type fileTypes
    else
      set chosenItem to choose file with prompt dialogTitle
    end if
  end if

  return POSIX path of chosenItem
end run
`;

export function hasLocalMacPicker(localDesktop = false, hostPlatform = process.platform) {
    if (!localDesktop || hostPlatform !== "darwin") return false;
    try {
        const consoleOwner = statSync("/dev/console").uid;
        return consoleOwner > 0 && consoleOwner === userInfo().uid && existsSync("/usr/bin/osascript");
    } catch {
        return false;
    }
}

export function browserPicker(options: PathPickerOptions): PathPickerOffer["picker"] | undefined {
    if (options.nativePicker || (options.localDesktop && (options.macPickerAvailable ?? hasLocalMacPicker(true)))) return;
    return options.manualOnly ? "manual" : "browse";
}

export async function pickPath(options: PathPickerOptions = {}): Promise<PathPickResult | PathPickerOffer> {
    const kind = normalizePathPickerKind(options.kind);
    const picker = browserPicker(options);
    if (picker) return { kind, picker };
    const multiple = kind === "file" && options.multiple === true;
    const title = String(options.title || "");
    const defaultLocation = defaultLocationForPath(options.defaultPath, options.bundleRoot);
    if (options.nativePicker) {
        const result = await runTauriNativePicker(options.nativePicker, kind, title, defaultLocation, multiple, undefined, options.signal);
        if (!result) {
            return { kind, cancelled: true };
        }
        return multiple ? { path: result.paths.join("\n"), paths: result.paths, kind, cancelled: false } : { path: result.path, kind, cancelled: false };
    }
    const result = await runMacOSPicker(kind, title || (kind === "directory" ? "Choose directory" : multiple ? "Choose files" : "Choose file"), defaultLocation, multiple, options.signal);
    if (!result) {
        return { kind, cancelled: true };
    }
    if (multiple) {
        const paths = result.split(/\r?\n/).map((entry) => entry.trim()).filter(Boolean);
        return paths.length ? { path: paths.join("\n"), paths, kind, cancelled: false } : { kind, cancelled: true };
    }
    return { path: result, kind, cancelled: false };
}

export function normalizePathPickerKind(value: unknown): PathPickerKind {
    if (value === "directory" || value === "folder") {
        return "directory";
    }
    if (value === "file" || value === "bundle") {
        return value;
    }
    throw new Error("Path picker kind must be file, directory, or bundle.");
}

async function runMacOSPicker(kind: PathPickerKind, title: string, defaultLocation: string, multiple: boolean, signal?: AbortSignal): Promise<string | null> {
    return new Promise((resolve, reject) => {
        const fileTypes = kind === "bundle" ? BUNDLE_FILE_EXTENSIONS : [];
        execFile("/usr/bin/osascript", ["-e", macOSPickerScript, kind, title, defaultLocation, multiple ? "true" : "false", ...fileTypes], { encoding: "utf8", ...(signal ? { signal } : {}) }, (error, stdout, stderr) => {
            if (!error) {
                resolve(stdout.trim());
                return;
            }
            if (isUserCancelled(error, stderr)) {
                resolve(null);
                return;
            }
            reject(new Error(stderr.trim() || error.message));
        });
    });
}

/** Reads and removes the Tauri picker endpoint from the environment so child commands never inherit it. */
export function takeNativePickerEndpoint(token: string, environment: NodeJS.ProcessEnv = process.env): NativePickerEndpoint | undefined {
    const rawPort = environment.GFC_NATIVE_PICKER_PORT;
    delete environment.GFC_NATIVE_PICKER_PORT;
    if (rawPort == null || rawPort === "") {
        return undefined;
    }
    const port = Number(rawPort);
    if (!Number.isInteger(port) || port <= 0 || port > 65535) {
        throw new Error(`Invalid GFC_NATIVE_PICKER_PORT: ${rawPort}`);
    }
    return { port, token };
}

function requestTauriNativePicker(
    endpoint: NativePickerEndpoint,
    params: URLSearchParams,
    signal?: AbortSignal,
): Promise<{ status: number; body: string }> {
    // Use node:http with timeout disabled rather than undici fetch(), whose 5-minute
    // default headersTimeout aborts open OS dialogs while a user is still browsing.
    return new Promise((resolve, reject) => {
        if (signal?.aborted) {
            reject(signal.reason instanceof Error ? signal.reason : new Error("Native picker request aborted."));
            return;
        }
        let settled = false;
        const finish = (error?: unknown, result?: { status: number; body: string }) => {
            if (settled) return;
            settled = true;
            if (error !== undefined) reject(error);
            else if (result) resolve(result);
        };
        const request = httpRequest({
            agent: false,
            hostname: "127.0.0.1",
            port: endpoint.port,
            path: `/pick?${params}`,
            method: "GET",
            headers: { [apiTokenHeader]: endpoint.token },
            timeout: 0,
            ...(signal ? { signal } : {}),
        }, (response) => {
            const chunks: Buffer[] = [];
            let ended = false;
            response.on("data", (chunk: Buffer | string) => {
                chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
            });
            response.once("end", () => {
                ended = true;
                finish(undefined, {
                    status: response.statusCode ?? 500,
                    body: Buffer.concat(chunks).toString("utf8"),
                });
            });
            response.once("close", () => {
                if (!ended) {
                    finish(signal?.aborted
                        ? (signal.reason instanceof Error ? signal.reason : new Error("Native picker request aborted."))
                        : new Error("Native picker connection closed before completing."));
                }
            });
            response.once("error", (error) => finish(error));
        });
        request.setTimeout(0);
        request.once("error", (error) => finish(error));
        request.end();
    });
}

async function runTauriNativePicker(endpoint: NativePickerEndpoint, kind: PathPickerKind | "save", title: string, defaultLocation: string, multiple: boolean, filename?: string, signal?: AbortSignal): Promise<{ path: string; paths: string[] } | null> {
    const params = new URLSearchParams({
        kind,
        title,
        defaultPath: defaultLocation ? path.resolve(defaultLocation) : "",
        ...(multiple ? { multiple: "true" } : {}),
        ...(filename ? { filename } : {}),
    });
    const response = await requestTauriNativePicker(endpoint, params, signal);
    let payload: { cancelled?: boolean; path?: unknown; paths?: unknown; error?: unknown } = {};
    try {
        payload = JSON.parse(response.body) as typeof payload;
    } catch {
        if (response.status >= 200 && response.status < 300) {
            throw new Error("Native picker returned an invalid response.");
        }
    }
    if (response.status < 200 || response.status >= 300) {
        throw new Error(String(payload?.error || `Native picker failed with HTTP ${response.status}`));
    }
    if (payload.cancelled) {
        return null;
    }
    if (kind === "save") {
        if (typeof payload.path !== "string" || !path.isAbsolute(payload.path) || payload.path.includes("\0") ||
            /^[/\\]{2}/.test(payload.path) ||
            (process.platform === "win32" && (!/^[A-Za-z]:[\\/]/.test(payload.path) || payload.path.slice(2).includes(":")))) {
            throw new Error("Native picker did not return an absolute save path.");
        }
        return { path: payload.path, paths: [payload.path] };
    }
    const paths = Array.isArray(payload.paths)
        ? payload.paths.map((entry) => String(entry || "").trim()).filter(Boolean)
        : String(payload.path || "").split(/\r?\n/).map((entry) => entry.trim()).filter(Boolean);
    if (!paths.length) {
        return null;
    }
    return { path: paths[0] ?? "", paths };
}

export async function pickSavePath(endpoint: NativePickerEndpoint, filename: string, signal: AbortSignal) {
    return (await runTauriNativePicker(endpoint, "save", "", "", false, filename, signal))?.path;
}

function isUserCancelled(error: { code?: string | number | null } | null, stderr: string | Buffer | undefined): boolean {
    return String(error?.code) === "1" && /User canceled|User cancelled/i.test(String(stderr ?? ""));
}

function defaultLocationForPath(rawPath: unknown, bundleRoot: string | undefined): string {
    const candidate = normalizeDefaultPath(rawPath, bundleRoot);
    if (!candidate) {
        return existingDirectory(bundleRoot) ?? "";
    }
    const exactDirectory = existingDirectory(candidate);
    if (exactDirectory) {
        return exactDirectory;
    }
    const exactParent = existingParentDirectory(candidate);
    if (exactParent) {
        return exactParent;
    }
    return existingDirectory(bundleRoot) ?? "";
}

function normalizeDefaultPath(rawPath: unknown, bundleRoot: string | undefined): string {
    const first = typeof rawPath === "string" ? (rawPath.split(/\r?\n/).map((line) => line.trim()).find(Boolean) ?? "") : "";
    if (!first) {
        return "";
    }
    return resolveUserPath(first, bundleRoot || process.cwd());
}

function existingParentDirectory(candidate: string): string | undefined {
    let current = path.dirname(candidate);
    while (current && current !== path.dirname(current)) {
        const directory = existingDirectory(current);
        if (directory) {
            return directory;
        }
        current = path.dirname(current);
    }
    return existingDirectory(current);
}

function existingDirectory(candidate: unknown): string | undefined {
    if (typeof candidate !== "string" || !candidate || !existsSync(candidate)) {
        return undefined;
    }
    const info = statSync(candidate);
    if (info.isDirectory()) {
        return candidate;
    }
    if (info.isFile()) {
        return path.dirname(candidate);
    }
    return undefined;
}
