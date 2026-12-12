import { homedir } from "node:os";
import path from "node:path";
import { relocatePath } from "../../../shared/workspace-paths.js";

const homeToken = process.platform === "win32" ? "%USERPROFILE%" : "~";

/** Present local paths without spelling out the home directory. Never use as an IO path. */
export function nextLocalPath(value: string) {
    return relocatePath(value, homedir(), homeToken);
}

/** Check the typed spelling before path.join or normalization can hide aliases. */
export function hasUnsafeLocalPathComponents(value: string, platform = process.platform) {
    if (value.includes("\0") || /^[/\\]{2}/.test(value)) return true;
    return value.split(/[\\/]/).some((part, index) => part === ".." ||
        (platform === "win32" && (/[. ]$/.test(part) || (part.includes(":") && !(index === 0 && /^[A-Za-z]:$/.test(part))))));
}

export function resolveNextLocalPath(value: string) {
    if (value === homeToken) return homedir();
    const suffix = value.slice(homeToken.length);
    if (!value.startsWith(homeToken) || !/^[\\/]/.test(suffix)) return value;
    return path.join(homedir(), suffix);
}
