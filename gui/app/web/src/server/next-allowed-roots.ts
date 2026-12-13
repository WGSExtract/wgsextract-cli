import { constants } from "node:fs";
import { access, realpath, stat } from "node:fs/promises";
import path from "node:path";
import { writeFileAtomically } from "./atomic-file.js";
import { readOptionalFlatToml, readOptionalRawFlatToml, serializeConfigToml } from "./config-toml.js";
import { HttpError } from "./errors.js";
import { hasUnsafeLocalPathComponents } from "./next-local-path.js";
import { withSettingsFileLock } from "./settings-lock.js";

const key = "server_allowed_paths";

function configured(values: Record<string, unknown> | null): string[] {
    const raw = values?.[key];
    if (typeof raw === "string") return raw ? [raw] : [];
    if (Array.isArray(raw)) return raw.filter((value): value is string => typeof value === "string" && value !== "");
    return [];
}

export async function readAllowedRoots(target: string) {
    return configured(await readOptionalFlatToml(target));
}

export async function changeAllowedRoots(
    config: string, expected: unknown, action: unknown, folder: unknown, confirmedCanonicalPath: unknown,
    checkTarget: (target: string) => Promise<void>,
) {
    if (!Array.isArray(expected) || expected.some((value) => typeof value !== "string") ||
        typeof folder !== "string" || (action !== "add" && action !== "remove") ||
        (action === "add" && typeof confirmedCanonicalPath !== "string")) {
        throw new HttpError(400, "invalidRootChange");
    }
    return withSettingsFileLock(config, async (target) => {
        await checkTarget(target);
        const values = await readOptionalRawFlatToml(target) ?? {};
        const roots = configured(values);
        if (expected.length !== roots.length || roots.some((root, index) => root !== expected[index])) {
            throw new HttpError(409, "allowedRootsChanged");
        }
        let next: string[];
        if (action === "add") {
            const resolved = await canonicalAllowedFolder(folder);
            if (resolved !== confirmedCanonicalPath) throw new HttpError(409, "invalidAllowedRoot");
            if (roots.some((root) => path.relative(root, resolved) === "")) return { roots, changed: false };
            next = [...roots, resolved];
        } else {
            next = roots.filter((root) => root !== folder);
            if (next.length === roots.length) return { roots, changed: false };
        }
        await writeFileAtomically(target, serializeConfigToml({ ...values, [key]: next }));
        return { roots: next, changed: true };
    });
}

export async function canonicalAllowedFolder(folder: string) {
    if (!path.isAbsolute(folder) || hasUnsafeLocalPathComponents(folder)) throw new HttpError(400, "invalidAllowedRoot");
    try {
        const resolved = await realpath(folder);
        if (resolved === path.parse(resolved).root || /^[\\/]{2}/.test(resolved) || !(await stat(resolved)).isDirectory()) {
            throw new Error("Not a local directory");
        }
        await access(resolved, constants.R_OK | constants.X_OK);
        return resolved;
    } catch { throw new HttpError(400, "invalidAllowedRoot"); }
}
