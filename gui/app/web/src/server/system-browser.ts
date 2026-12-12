import { spawn } from "node:child_process";

export interface ExternalProcessOptions {
    cwd?: string;
    env?: NodeJS.ProcessEnv;
    explorer?: boolean;
    showWindow?: boolean;
    windowsVerbatimArguments?: boolean;
    failureMessage?: (code: number | null) => string;
}

export type LaunchExternalProcess = (
    executable: string,
    args: string[],
    options?: ExternalProcessOptions,
) => Promise<void>;

export function systemOpener(platform: NodeJS.Platform = process.platform) {
    return platform === "win32" ? "explorer.exe" : platform === "darwin" ? "/usr/bin/open" : "xdg-open";
}

export function openSystemBrowser(url: URL): Promise<void> {
    return launchBrowserProcess(systemOpener(), [url.href], process.platform === "win32");
}

export function launchBrowserProcess(executable: string, args: string[], explorer = false): Promise<void> {
    return launchExternalProcess(executable, args, {
        explorer,
        showWindow: explorer,
        failureMessage: () => "The system browser launcher failed.",
    });
}

export function launchExternalProcess(
    executable: string,
    args: string[],
    options: ExternalProcessOptions = {},
): Promise<void> {
    const explorer = options.explorer ?? false;
    const showWindow = options.showWindow ?? explorer;
    return new Promise((resolve, reject) => {
        const child = spawn(executable, args, {
            ...(options.cwd !== undefined ? { cwd: options.cwd } : {}),
            ...(options.env !== undefined ? { env: options.env } : {}),
            shell: false,
            detached: true,
            stdio: "ignore",
            windowsHide: !showWindow,
            ...(options.windowsVerbatimArguments ? { windowsVerbatimArguments: true } : {}),
        });
        // xdg-open and other external launchers may stay alive until the opened app exits.
        // Catch immediate spawn or launcher failures without waiting for, capturing, or
        // registering an external browser or file manager in processManager's teardown set.
        let settled = false;
        let timer: ReturnType<typeof setTimeout> | undefined;
        const finish = (error?: Error) => {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            if (error) reject(error);
            else resolve();
        };
        child.once("spawn", () => {
            child.unref();
            timer = setTimeout(() => finish(), 500);
        });
        child.once("error", (error) => finish(error));
        child.once("exit", (code) => {
            if (code === 0 || (code === 1 && explorer)) finish();
            else finish(new Error(options.failureMessage?.(code) ?? `${executable} exited with code ${code ?? "unknown"}.`));
        });
    });
}
