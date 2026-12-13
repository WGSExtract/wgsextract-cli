import { stat } from "node:fs/promises";
import path from "node:path";
import { resultDocumentPaths, type ResultDocument } from "../../../shared/result-document.js";
import { defaultPolicy } from "../../../shared/policy.js";
import { errnoCode, errorMessage, HttpError } from "./errors.js";
import { launchExternalProcess, systemOpener, type LaunchExternalProcess } from "./system-browser.js";

export { systemOpener };

export interface OpenerCommand {
    opener: string;
    args: string[];
    windowsVerbatimArguments?: boolean;
}

const maxRememberedPaths = defaultPolicy().limits.library.max_remembered_paths;

/**
 * Paths listed by result documents this server read. Only these can be opened or revealed
 * through the API, so a page cannot ask the app to open arbitrary files.
 */
export class ResultPaths {
    private readonly paths = new Set<string>();

    /** Remembers the document's paths, resolved against the directory its command ran in. */
    remember(document: ResultDocument | null | undefined, cwd: string) {
        for (const filePath of document ? resultDocumentPaths(document) : []) {
            const absolutePath = path.resolve(cwd, filePath);
            this.paths.delete(absolutePath);
            this.paths.add(absolutePath);
        }
        for (const stale of [...this.paths].slice(0, -maxRememberedPaths)) {
            this.paths.delete(stale);
        }
    }

    has(filePath: string) {
        return this.paths.has(filePath);
    }
}

/** Opens a path with the system's default app or, with `reveal`, shows it in the file manager. */
export async function openResultPath(
    filePath: string,
    reveal: boolean,
    paths: ResultPaths,
    cwd: string,
    launchExternal: LaunchExternalProcess = launchExternalProcess,
) {
    // A relative path is relative to the action's working directory.
    const absolutePath = path.resolve(cwd, filePath);
    if (!paths.has(absolutePath)) {
        throw new HttpError(403, "Only files listed in an action's result can be opened.");
    }
    try {
        await stat(absolutePath);
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT" || errnoCode(error) === "ENOTDIR") {
            throw new HttpError(404, `File not found: ${filePath}`);
        }
        throw error;
    }
    await launchCheckedResultPath(absolutePath, reveal, cwd, launchExternal);
}

/** Callers must authorize and check the file before invoking the platform file manager. */
export function revealResultPath(
    filePath: string,
    cwd: string,
    launchExternal: LaunchExternalProcess = launchExternalProcess,
) {
    return launchCheckedResultPath(filePath, true, cwd, launchExternal);
}

export function launchCheckedResultPath(
    filePath: string,
    reveal: boolean,
    cwd: string,
    launchExternal: LaunchExternalProcess = launchExternalProcess,
) {
    const command: OpenerCommand = reveal ? revealCommand(filePath) : { opener: systemOpener(), args: [filePath] };
    return launchResultPath(command, cwd, filePath, launchExternal);
}

async function launchResultPath(
    command: OpenerCommand,
    cwd: string,
    filePath: string,
    launchExternal: LaunchExternalProcess,
) {
    try {
        await launchExternal(command.opener, command.args, {
            cwd,
            env: process.env,
            explorer: process.platform === "win32",
            showWindow: true,
            ...(command.windowsVerbatimArguments ? { windowsVerbatimArguments: true } : {}),
            failureMessage: (code) => `${command.opener} could not open ${filePath} (exit ${code ?? "unknown"}).`,
        });
    }
    catch (error) {
        if (error instanceof HttpError) throw error;
        throw new HttpError(500, errorMessage(error) || `${command.opener} could not open ${filePath}.`);
    }
}

export function revealCommand(filePath: string, platform: NodeJS.Platform = process.platform): OpenerCommand {
    if (platform === "darwin") {
        return { opener: "/usr/bin/open", args: ["-R", filePath] };
    }
    if (platform === "win32") {
        // Explorer expects /select,"C:\path with spaces" verbatim rather than quoting the whole argument.
        if (/["\0-\x1f]/.test(filePath)) {
            throw new HttpError(400, "Path cannot be revealed in Explorer.");
        }
        return {
            opener: "explorer.exe",
            args: [`/select,"${filePath}"`],
            windowsVerbatimArguments: true,
        };
    }
    // Linux file managers have no common "select this file" request; open its folder.
    return { opener: "xdg-open", args: [path.dirname(filePath)] };
}
