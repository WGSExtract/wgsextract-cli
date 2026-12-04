import { mkdir, readFile, realpath, stat } from "node:fs/promises";
import path from "node:path";
import type { LooseRecord } from "../../../shared/types.js";
import { displayWorkspacePath } from "../../../shared/workspace-paths.js";
import { volumeNameForPath } from "./action-runner.js";
import { errnoCode, HttpError } from "./errors.js";
import type { RequestHandlerContext } from "./routes/context.js";
import { realPathAllowingMissing } from "./settings-lock.js";
import { usersWorkspaceFor } from "./users-workspace.js";

type Folder = { path: string; ready: boolean; allowed: boolean };

function folder(value: unknown): Folder {
    if (!value || typeof value !== "object" || !("path" in value) ||
        typeof value.path !== "string" || !path.isAbsolute(value.path)) {
        return { path: "", ready: false, allowed: false };
    }
    return {
        path: value.path,
        // The CLI reports a missing default genomes/ as available when its library is connected.
        ready: ("exists" in value && value.exists === true) || ("available" in value && value.available === true),
        allowed: "allowed" in value && value.allowed === true,
    };
}

function within(child: string, parent: string) {
    const relative = path.relative(parent, child);
    return relative !== "" && relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

function missingFolders(status: LooseRecord) {
    const folders = [folder(status.referenceLibrary), folder(status.referenceGenomeLibrary)];
    return [...new Map(folders.filter((item) => !item.ready).map((item) => [item.path, item])).values()];
}

async function localFolderTargets(context: RequestHandlerContext, missing: Folder[]) {
    const workspace = usersWorkspaceFor(context.bundleRoot);
    const root = await realpath(workspace).catch(() => undefined);
    if (!root || !missing.every((item) => item.path && within(item.path, workspace))) return;
    const targets = await Promise.all(missing.map((item) => realPathAllowingMissing(item.path).catch(() => "")));
    if (!targets.every((target) => target && within(target, root))) return;
    const absent = await Promise.all(targets.map((target) => stat(target).then(() => false, (error) => errnoCode(error) === "ENOENT")));
    if (absent.every(Boolean)) return targets;
}

export async function referenceFolders(context: RequestHandlerContext, status: LooseRecord) {
    const genomes = folder(status.referenceGenomeLibrary);
    const missing = missingFolders(status);
    const targets = missing.length ? await localFolderTargets(context, missing) : undefined;
    const state = missing.length === 0 ? "ready" : targets ? "setup" : "unavailable";
    const disk = genomes.ready ? await referenceDiskName(genomes.path, context) : undefined;
    const paths = missing.map((item) => item.path).filter(Boolean);
    const roots = { users: usersWorkspaceFor(context.bundleRoot), bundle: context.bundleRoot };
    return {
        state,
        canCreate: Boolean(targets && missing.every((item) => item.allowed)),
        disk,
        missing: paths,
        missingLabels: paths.map((folderPath) => displayWorkspacePath(folderPath, roots)),
    };
}

export async function createReferenceFolders(context: RequestHandlerContext, status: LooseRecord, expected: unknown[]) {
    const missing = missingFolders(status);
    if (missing.length !== expected.length || missing.some((item, index) => item.path !== expected[index])) {
        throw new HttpError(409, "The reference folder settings changed. Refresh and try again.");
    }
    if (!missing.length) return;
    const targets = missing.every((item) => item.allowed) && await localFolderTargets(context, missing);
    if (!targets) throw new HttpError(409, "Reference folders cannot be created in this workspace.");
    for (const target of targets) {
        await mkdir(target, { recursive: true });
    }
}

async function referenceDiskName(folderPath: string, context: RequestHandlerContext) {
    try {
        const probe = await realpath(folderPath);
        if (!(await stat(probe)).isDirectory()) return;
        if (process.platform !== "linux") {
            return await volumeNameForPath(probe, context.bundleRoot, context.runProcess);
        }
        const mounts = (await readFile("/proc/self/mountinfo", "utf8")).split("\n").map((row) =>
            row.split(" ")[4]?.replace(/\\([0-7]{3})/g, (_, code: string) => String.fromCharCode(parseInt(code, 8))))
            .filter((mount): mount is string => !!mount && (mount === probe || within(probe, mount)))
            .sort((a, b) => b.length - a.length);
        if (mounts[0]) return path.basename(mounts[0]) || mounts[0];
    } catch { /* The filesystem may have gone away after inventory. */ }
}
