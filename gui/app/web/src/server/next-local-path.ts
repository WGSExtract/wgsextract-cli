import { homedir } from "node:os";
import path from "node:path";
import { relocatePath } from "../../../shared/workspace-paths.js";

const homeToken = process.platform === "win32" ? "%USERPROFILE%" : "~";

/** Present local paths without spelling out the home directory. Never use as an IO path. */
export function nextLocalPath(value: string) {
    return relocatePath(value, homedir(), homeToken);
}

export function resolveNextLocalPath(value: string) {
    if (value === homeToken) return homedir();
    const suffix = value.slice(homeToken.length);
    if (!value.startsWith(homeToken) || !/^[\\/]/.test(suffix)) return value;
    return path.join(homedir(), suffix);
}
