import { copyFile, lstat, mkdir, mkdtemp, readFile, readdir, readlink, realpath, rename, rm, rmdir, statfs, utimes } from "node:fs/promises";
import path from "node:path";
import { configEditorControls } from "../../../shared/rendering.js";
import { parseConfigToml as parseToml, serializeConfigToml as serializeToml } from "./config-toml.js";
import type { BundleManifest, ControlSpec } from "../../../shared/types.js";
import { isSameOrInsidePath, relocatePath } from "../../../shared/workspace-paths.js";
import { writeFileAtomically } from "./atomic-file.js";
import { bundleStatePath } from "./bundle-state.js";
import { errnoCode, errorMessage, HttpError } from "./errors.js";
import { configPath, expandWorkspaceToken, resolveUserPath } from "./paths.js";
import { resolveNextLocalPath } from "./next-local-path.js";
import { realPathAllowingMissing, withSettingsFileLock } from "./settings-lock.js";
import { relocateSettingsFile, relocateStrings, restoreRewrittenFile, type RewrittenFile } from "./settings-relocation.js";
import { assertSettingsFileUnlocked, withWorkspaceMove, workspaceActivityDirectory } from "./workspace-activity.js";
import { createLink, type FolderMove, type PlannedLink, planLink, planLinks, type RelinkedLink, relinkMovedFolder, restoreLinks } from "./workspace-links.js";
import type { MovedConfigPath } from "./workspace-location.js";
import { refuseLinkedMoveFolders } from "./workspace-move-guard.js";
import { assertCurrentUsersWorkspace, defaultUsersWorkspaceRoot, recordWorkspaceMove, saveUsersWorkspace, usersWorkspaceFor } from "./users-workspace.js";

/** What to move: the users workspace to `folder` (null: its default location), or with `setting`, that setting's folder. */
export interface WorkspaceMoveTarget {
    folder: string | null;
    setting?: {
        controlID: string; key: string;
        expected?: { path: string; target: string; value: string };
    } | undefined;
}

export interface WorkspaceMoveRequest extends WorkspaceMoveTarget {
    manifest: BundleManifest;
    sourceRoot: string;
    bundleRoot: string;
    onProgress: (percent: number) => void | Promise<void>;
    beforeMove?: () => Promise<void>;
    signal: AbortSignal;
}

/**
 * Moves the users workspace and everything in it, or the folder one path setting names, then points the settings
 * file, and the app's saved state, at the new place. The original stays whole until the new one is complete, so a
 * failure or cancelled copy loses nothing. Returns the recoverable original's path for a cross-volume move.
 */
export function moveWorkspace(request: WorkspaceMoveRequest): Promise<string | undefined> {
    return withWorkspaceMove(() => moveWorkspaceNow(request));
}

async function moveWorkspaceNow(request: WorkspaceMoveRequest) {
    await assertCurrentUsersWorkspace(request.manifest, request.bundleRoot);
    if (request.setting) {
        return moveSettingFolder(request, request.setting);
    }
    const { manifest, bundleRoot, folder } = request;
    if (folder != null && !path.isAbsolute(folder)) {
        throw new HttpError(400, `The users workspace folder must be an absolute path: ${folder}`);
    }
    const from = usersWorkspaceFor(bundleRoot);
    const target = folder == null ? await defaultUsersWorkspaceRoot(manifest) : path.resolve(folder);
    if (!target || path.relative(from, bundleRoot) === "") {
        throw new HttpError(400, "This bundle has no users workspace to move.");
    }
    await prepareMove(request, [from, folder ?? target, target]);
    if (path.relative(from, target) === "") {
        await saveUsersWorkspace(manifest, folder == null ? null : target);
        return;
    }
    return moveFolderAndPaths(request, from, target, (movedConfigs) =>
        recordWorkspaceMove(manifest, folder == null ? null : target, movedConfigs));
}

/** Moves what one path setting names to `folder`, then saves the setting; a missing or empty one only saves it. */
async function moveSettingFolder(request: WorkspaceMoveRequest, setting: NonNullable<WorkspaceMoveTarget["setting"]>) {
    const { manifest, bundleRoot, folder } = request;
    const control = configEditorControls(manifest).find((candidate) => candidate.id === setting.controlID);
    const spec = control?.settings?.find((candidate) => (candidate.key ?? candidate.id) === setting.key);
    if (!control?.configFile || !spec?.moveContents) {
        throw new HttpError(400, `${setting.key} is not a folder the app can move.`);
    }
    const expandedFolder = folder ? expandWorkspaceToken(folder, bundleRoot) : "";
    if (!expandedFolder || !path.isAbsolute(expandedFolder)) {
        throw new HttpError(400, `The new folder must be an absolute path: ${folder ?? ""}`);
    }
    const settingsFile = (await configFiles(manifest, bundleRoot)).get(control.id);
    if (!settingsFile) {
        throw new HttpError(400, `${control.label ?? control.id} does not declare a settings file.`);
    }
    await assertSettingsFileUnlocked(settingsFile);
    const values = parseToml(await readSettingsText(settingsFile) ?? "");
    const raw = values[setting.key] ?? spec.value;
    const current = typeof raw === "string" ? expandWorkspaceToken(raw, bundleRoot) : "";
    const { expected } = setting;
    if (expected && (settingsFile !== expected.path || await realPathAllowingMissing(settingsFile) !== expected.target ||
        resolveUserPath(resolveNextLocalPath(expected.value), bundleRoot) !== resolveUserPath(current, bundleRoot))) {
        throw new HttpError(409, "workspaceMoveStale");
    }
    const target = path.resolve(expandedFolder);
    await prepareMove(request, [...(path.isAbsolute(current) ? [current] : []), expandedFolder, target]);
    const save = async () => {
        const latestFile = (await configFiles(manifest, bundleRoot)).get(control.id);
        if (!latestFile) {
            throw new HttpError(400, `${control.label ?? control.id} does not declare a settings file.`);
        }
        await withSettingsFileLock(latestFile, async (file) => {
            const previous = await readSettingsText(file);
            const latest = parseToml(previous ?? "");
            if (setting.key === "mygenomes_library") {
                delete latest.dataset_library;
                delete latest.genome_library;
            }
            await writeFileAtomically(file, serializeToml({ ...latest, [setting.key]: target }));
            try {
                await recordWorkspaceMove(manifest);
            } catch (error) {
                if (previous === null) await rm(file, { force: true });
                else await writeFileAtomically(file, previous);
                throw error;
            }
        });
    };
    if (!current || !path.isAbsolute(current) || path.relative(current, target) === "" || (await isEmptyOrMissing(current))) {
        await save();
        return;
    }
    return moveFolderAndPaths(request, current, target, save);
}

/** Moves `from` to `to`, then rewrites saved paths into it and runs `save`; puts everything back if a step fails. */
async function moveFolderAndPaths(request: WorkspaceMoveRequest, from: string, to: string, save: (movedConfigs: readonly MovedConfigPath[]) => Promise<void>) {
    const { manifest, sourceRoot, bundleRoot, onProgress, signal } = request;
    const settingsFiles = new Set((await configFiles(manifest, bundleRoot)).values());
    for (const control of configEditorControls(manifest)) {
        const declared = settingsFileOf(control, undefined, bundleRoot);
        if (declared) settingsFiles.add(declared);
    }
    for (const file of settingsFiles) await assertSettingsFileUnlocked(file);
    if (request.setting) {
        await assertMovableSettingFolder(from, [usersWorkspaceFor(bundleRoot), sourceRoot, bundleRoot, ...settingsFiles]);
    }
    const coordination = await existingRealPath(workspaceActivityDirectory());
    if (isSameOrInsidePath(await existingRealPath(from), coordination)) {
        throw new HttpError(400, "workspaceMoveProtectedFolder");
    }
    await assertUsableTarget(to, from, [sourceRoot, bundleRoot, coordination]);
    const move: FolderMove = { from, fromReal: await existingRealPath(from), to };
    const movedConfigs = new Map<string, string>();
    for (const settingsFile of settingsFiles) {
        const relocated = relocatePath(settingsFile, from, to);
        if (relocated !== settingsFile) {
            const parent = await existingRealPath(path.dirname(settingsFile));
            const canonical = path.join(parent, path.basename(settingsFile));
            movedConfigs.set(settingsFile, relocated);
            // A directory link may lead out of the workspace. Redirect its moved
            // spelling, but never redirect a config outside the original tree.
            if (isSameOrInsidePath(move.fromReal, canonical)) {
                movedConfigs.set(canonical, relocated);
            }
            // A file symlink also has an independently usable config path.
            // Redirect its real target too if it moved with the link.
            const realFile = await existingRealPath(settingsFile);
            const realDestination = relocatePath(realFile, move.fromReal, to);
            if (realDestination !== realFile) {
                movedConfigs.set(realFile, realDestination);
            }
        }
    }
    // Planned while what the links lead to is still in place.
    const links = await lstat(from).then((info) => info.isDirectory(), () => false) ? await planLinks(move, signal) : new Map<string, PlannedLink>();
    await mkdir(path.dirname(to), { recursive: true });
    await rmdir(to).catch(ignoreMissing);
    const renamed = await renameIfSameVolume(from, to);
    const recovery = renamed ? undefined : await reserveRecovery(move.fromReal);
    if (recovery) {
        try {
            await copyFolder(move, links, onProgress, signal);
        } catch (error) {
            await removeEmptyRecovery(recovery);
            throw error;
        }
    }
    const rewritten: RewrittenFile[] = [];
    const relinked: RelinkedLink[] = [];
    let retired = false;
    try {
        // A copy made its links point at the new place already; a renamed folder's still hold what they did.
        if (renamed) {
            await relinkMovedFolder(move, links.values(), relinked, signal);
        }
        const rewrittenSettings = new Set<string>();
        for (const settingsFile of settingsFiles) {
            // A settings file in the moved folder moved with it.
            const file = await existingRealPath(relocatePath(settingsFile, from, to));
            if (rewrittenSettings.has(file)) continue;
            rewrittenSettings.add(file);
            await relocateSettingsFile(file, from, to, rewritten);
        }
        await relocateBundleState(bundleRoot, from, to, rewritten);
        signal.throwIfAborted();
        if (recovery) {
            try {
                await rename(move.fromReal, recovery.original);
                retired = true;
            } catch (error) {
                throw new HttpError(409, `Could not set aside the original folder at ${from}. It may be a mount point or in use: ${errorMessage(error)}`);
            }
        }
        signal.throwIfAborted();
        await save([...movedConfigs]);
    }
    catch (error) {
        // Roll back as much as possible; a failed step must not replace the move's own error.
        const attempt = (step: string, undo: () => Promise<unknown>) => undo().catch((rollbackError: unknown) => {
            console.warn(`Could not roll back ${step}: ${String(rollbackError)}`);
        });
        let recoveryPath: string | undefined;
        if (recovery) {
            if (retired) {
                try {
                    await restoreWorkspace(recovery, move.fromReal);
                } catch (restoreError) {
                    recoveryPath = recovery.original;
                    console.warn(`Could not restore ${move.fromReal} from ${recoveryPath}: ${String(restoreError)}`);
                }
            }
            if (!recoveryPath) await removeEmptyRecovery(recovery);
        }
        for (const file of rewritten) {
            await attempt("a rewritten settings file", () => restoreRewrittenFile(file));
        }
        if (renamed) {
            await attempt("moved links", () => restoreLinks(move, relinked));
            await attempt(`folder ${to} to ${from}`, () => rename(to, from));
        }
        else {
            await attempt(`copied folder ${to}`, () => rm(to, { recursive: true, force: true }));
        }
        if (recoveryPath) {
            throw new HttpError(409, `${errorMessage(error)} The original folder is safe at ${recoveryPath}, but could not be restored to ${from}.`);
        }
        throw error;
    }
    await onProgress(100);
    return recovery?.original;
}

type WorkspaceRecovery = { container: string; original: string };

async function reserveRecovery(from: string): Promise<WorkspaceRecovery> {
    // Keep the original on its volume: even verifying a copy cannot rule out
    // a writer that still has the original inode open.
    const parent = path.dirname(from);
    const [sourceInfo, parentInfo] = await Promise.all([lstat(from), lstat(parent)]);
    if (from === parent || sourceInfo.dev !== parentInfo.dev) {
        throw new HttpError(409, `Cannot set aside ${from}: it is the root of a mounted volume. Choose a folder within the volume instead.`);
    }
    try {
        const container = await mkdtemp(path.join(parent, "workspace-move-recovery-"));
        return { container, original: path.join(container, path.basename(from)) };
    } catch (error) {
        throw new HttpError(409, `Moving across volumes requires a recovery folder beside the original. Could not create it in ${parent}: ${errorMessage(error)}`);
    }
}

async function restoreWorkspace({ original }: WorkspaceRecovery, from: string) {
    // A writer may have recreated the old folder. Keep both trees in that case.
    if (await lstat(from).catch(ignoreMissing)) throw new Error("The old location is in use again.");
    await rename(original, from);
}

async function removeEmptyRecovery({ container }: WorkspaceRecovery) {
    await rmdir(container).catch((error: unknown) => {
        console.warn(`Could not remove the empty recovery folder at ${container}: ${errorMessage(error)}`);
    });
}

async function prepareMove(request: WorkspaceMoveRequest, folders: string[]) {
    const paths = [...new Set(folders)];
    await refuseLinkedMoveFolders(...paths);
    if (request.beforeMove) {
        await request.beforeMove();
        // An action being stopped may have changed a folder after the first check.
        await refuseLinkedMoveFolders(...paths);
    }
}

async function assertMovableSettingFolder(from: string, protectedPaths: string[]) {
    const resolvedFrom = await existingRealPath(from);
    for (const protectedPath of protectedPaths) {
        if (isSameOrInsidePath(from, protectedPath) || isSameOrInsidePath(resolvedFrom, await existingRealPath(protectedPath))) {
            throw new HttpError(400, `Cannot move ${from}: it contains the workspace, bundle source or settings file ${protectedPath}. Move the users workspace with Change {{usersWorkspace}} under Users Workspace Settings instead.`);
        }
    }
}

async function existingRealPath(file: string): Promise<string> {
    return realpath(file).catch((error: unknown) => {
        if (errnoCode(error) === "ENOENT") {
            return path.resolve(file);
        }
        throw error;
    });
}

/** Each settings editor's file, by control ID: the one saved in the app's state, else its declared one. */
async function configFiles(manifest: BundleManifest, bundleRoot: string): Promise<Map<string, string>> {
    const saved = await readBundleState(bundleRoot);
    const chosen = (saved?.configFilePaths ?? {}) as Record<string, string | undefined>;
    const files = new Map<string, string>();
    for (const control of configEditorControls(manifest)) {
        const file = settingsFileOf(control, chosen[control.id], bundleRoot);
        if (file) {
            files.set(control.id, file);
        }
    }
    return files;
}

function settingsFileOf(control: ControlSpec, requested: string | undefined, bundleRoot: string) {
    if (!control.configFile) {
        return undefined;
    }
    try {
        return configPath(control, requested, bundleRoot);
    }
    catch {
        return configPath(control, undefined, bundleRoot);
    }
}

async function assertUsableTarget(target: string, from: string, roots: string[]) {
    for (const root of [from, ...roots]) {
        if (isSameOrInsidePath(root, target)) {
            throw new HttpError(400, `The new folder cannot be inside ${root}`);
        }
    }
    if (isSameOrInsidePath(target, from)) {
        throw new HttpError(400, `The new folder cannot hold ${from}`);
    }
    if (!(await isEmptyOrMissing(target))) {
        throw new HttpError(400, `${target} already has files in it. Choose another folder, or move or delete them first.`);
    }
}

async function isEmptyOrMissing(folder: string) {
    const entries = await readdir(folder).catch((error: unknown) => {
        if (errnoCode(error) === "ENOENT") {
            return [];
        }
        throw new HttpError(400, `Cannot use ${folder}: ${String(error)}`);
    });
    return entries.length === 0;
}

function ignoreMissing(error: unknown) {
    if (errnoCode(error) !== "ENOENT") {
        throw error;
    }
}

async function renameIfSameVolume(from: string, to: string) {
    try {
        await rename(from, to);
        return true;
    }
    catch (error) {
        if (errnoCode(error) === "EXDEV") {
            return false;
        }
        throw new HttpError(409, `Could not move ${from}. Close anything using files in it and try again: ${String(error)}`);
    }
}

/** Copies through a staging folder renamed into place at the end, so the target is never partly there. */
async function copyFolder(move: FolderMove, links: Map<string, PlannedLink>, onProgress: WorkspaceMoveRequest["onProgress"], signal: AbortSignal) {
    const { fromReal, to } = move;
    // Unique, so no folder already there is ever taken over or deleted.
    const staging = await mkdtemp(path.join(path.dirname(to), `.${path.basename(to)}.moving-`));
    try {
        // Read at its real path, as the OS finds it, even where its spelling has a `..` after a link.
        const files = await listEntries(fromReal);
        const totalBytes = files.reduce((sum, file) => sum + file.size, 0);
        const volume = await statfs(staging);
        const availableBytes = Number(volume.bavail) * Number(volume.bsize);
        if (totalBytes > availableBytes) {
            throw new HttpError(409, `Moving needs ${formatGB(totalBytes)} GB, but ${path.dirname(to)} has ${formatGB(availableBytes)} GB free.`);
        }
        let copiedBytes = 0;
        let reportedPercent = 0;
        for (const file of files) {
            signal.throwIfAborted();
            await copyEntry(move, links, staging, file);
            copiedBytes += file.size;
            const percent = totalBytes ? Math.floor(copiedBytes / totalBytes * 99) : 99;
            if (percent > reportedPercent) {
                reportedPercent = percent;
                await onProgress(percent);
            }
        }
        signal.throwIfAborted();
        await rename(staging, to);
    }
    catch (error) {
        await rm(staging, { recursive: true, force: true });
        throw error;
    }
}

function formatGB(bytes: number) {
    return (bytes / 1024 ** 3).toFixed(1);
}

interface CarriedEntry {
    relative: string;
    size: number;
    directory: boolean;
}

/** Files, and folders too, so that empty ones (a custom temp folder, say) still exist after the move. */
async function listEntries(root: string, relative = ""): Promise<CarriedEntry[]> {
    const files: CarriedEntry[] = [];
    for (const entry of await readdir(path.join(root, relative), { withFileTypes: true })) {
        const entryPath = path.join(relative, entry.name);
        if (entry.isDirectory()) {
            files.push({ relative: entryPath, size: 0, directory: true }, ...await listEntries(root, entryPath));
        }
        else {
            files.push({ relative: entryPath, size: (await lstat(path.join(root, entryPath))).size, directory: false });
        }
    }
    return files;
}

async function copyEntry(move: FolderMove, links: Map<string, PlannedLink>, toRoot: string, { relative, directory }: CarriedEntry) {
    const from = path.join(move.fromReal, relative);
    const to = path.join(toRoot, relative);
    if (directory) {
        await mkdir(to, { recursive: true });
        return;
    }
    await mkdir(path.dirname(to), { recursive: true });
    const info = await lstat(from);
    if (info.isSymbolicLink()) {
        // Links are recreated, never followed, so nothing outside the folder is pulled into the move.
        const link = links.get(relative) ?? await planLink(move, relative, await readlink(from));
        await createLink(link.moved, to, link.directory, path.join(move.to, relative));
        return;
    }
    await copyFile(from, to);
    await utimes(to, info.atime, info.mtime);
}

function readSettingsText(filePath: string): Promise<string | null> {
    return readFile(filePath, "utf8").catch((error: unknown) => {
        ignoreMissing(error);
        return null;
    });
}

async function readBundleState(bundleRoot: string): Promise<Record<string, unknown> | null> {
    return readFile(bundleStatePath(bundleRoot), "utf8").then((text) => JSON.parse(text) as Record<string, unknown>).catch((error: unknown) => {
        ignoreMissing(error);
        return null;
    });
}

/** The app's saved state holds paths too: the settings file chosen, and field values. */
async function relocateBundleState(bundleRoot: string, from: string, to: string, rewritten: RewrittenFile[]) {
    const statePath = bundleStatePath(bundleRoot);
    const text = await readFile(statePath, "utf8").catch((error: unknown) => {
        ignoreMissing(error);
        return null;
    });
    if (text != null) {
        rewritten.push({ filePath: statePath, text });
        const relocated = relocateStrings(JSON.parse(text) as unknown, from, to);
        await writeFileAtomically(statePath, `${JSON.stringify(relocated, null, 2)}\n`);
    }
}
