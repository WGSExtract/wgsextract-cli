import { mkdtemp, readFile, rm, stat, statfs } from "node:fs/promises";
import { homedir, platform, tmpdir } from "node:os";
import path from "node:path";
import { commandLine, evaluateNumeric, firstPathValue, interpolate, renderedCommand } from "../../../shared/rendering.js";
import { commandWithResultArguments, parseResultDocumentText, resultDocumentInFile, type ResultDocument, type ResultDocumentSpec } from "../../../shared/result-document.js";
import type { ActionSpec, BundleManifest, CommandContext, DataSourceError, DataSourcePayload, Labels, LastResultDocumentPaths, LooseRecord, ProcessResult, RunProcess, StringMap, ValueMap } from "../../../shared/types.js";
import { decodeXML, environmentKey, formatGB, resolveBundlePath, resolveUserPath, bundleEnvironment } from "./paths.js";
import { platformCommand } from "./platform-command.js";
import { isPlatformScriptReference, resolvePlatformScriptPath } from "./platform-scripts.js";
import { errnoCode, errorMessage } from "./errors.js";
import { alignmentHeaderFromHandle, isAlignmentHeaderFile, isIndexedAlignment } from "./alignment-state.js";
import { isDatalessReadRefused, openNoRecallRead, OnlineOnlyFileError, type CloudOfflineChecker } from "./cloud-offline.js";
import { isIndexedVariantFile, variantFileKind, variantStateFromHandle } from "./variant-state.js";
import { dataSourceTransform, transformedPayload, type DataSourceTransform } from "./data-source-transform.js";

/**
 * How long a data source may run when its manifest gives no `timeoutSeconds`. Windows starts a
 * bundle script through PowerShell, and Defender scans each new process and the files it opens,
 * so the same command takes a few seconds longer there, more while other pages' sources run.
 */
export function defaultDataSourceTimeoutMs(os: NodeJS.Platform = platform()): number {
    return os === "win32" ? 60_000 : 15_000;
}

export type ActionRunResult = ProcessResult & {
    startedAt: string;
    finishedAt: string;
    command: string;
    /** Set when the action declares a result document: the parsed document, or null when the command wrote none. */
    resultDocument?: ResultDocument | null;
    /** Set when the app streams the run: its saved last result documents once this run finished. */
    lastResultDocumentPaths?: LastResultDocumentPaths;
};

export type ActionEvent =
    | { type: "submission-pending"; jobID: string | null }
    | { type: "start"; command: string; startedAt: string; jobID?: string; historyJobID?: string }
    | { type: "output"; stream: "stdout" | "stderr"; text: string }
    | { type: "complete"; result: ActionRunResult };

export type ActionEmit = (event: ActionEvent) => unknown;

interface DataSourceSpec {
    path: string;
    arguments: string[];
    optionalArguments: string[][];
    environment: StringMap;
    workingDirectory?: string;
    /** How long the script may run; defaultDataSourceTimeoutMs() unless the manifest says otherwise. */
    timeoutMs?: number;
    transform?: DataSourceTransform;
}

export type PrecheckEvaluation = {
    severity: "warning" | "info";
    title: string;
    message: string;
    requiredGB: number;
    availableGB: number;
    path: string;
    pathLabel: string;
};

export async function runAction(
    action: ActionSpec,
    context: CommandContext,
    signal: AbortSignal | undefined,
    bundleRoot: string,
    runProcess: RunProcess,
    emit: ActionEmit = () => { },
    resultSpec?: ResultDocumentSpec,
    extraEnv?: StringMap,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<ActionRunResult> {
    if (!action?.command) {
        throw new Error("Missing action command.");
    }
    const resolvedContext = await contextWithFileState(context, bundleRoot, checkOnlineOnly);
    const documentDirectory = resultSpec && resultDocumentInFile(resultSpec) ? await mkdtemp(path.join(tmpdir(), "wgsextract-gui-result-")) : undefined;
    const documentPath = documentDirectory ? path.join(documentDirectory, "result.json") : "";
    try {
        const rendered = renderedCommand(commandWithResultArguments(action.command, resultSpec, documentPath, action.resultCard === true), resolvedContext);
        const executable = isPlatformScriptReference(rendered.executable, bundleRoot)
            ? await resolvePlatformScriptPath(rendered.executable, bundleRoot)
            : rendered.executable;
        const display = await platformCommand(executable, rendered.arguments ?? []);
        const startedAt = new Date().toISOString();
        await emit({ type: "start", command: commandLine(display.executable, display.args), startedAt });
        // A document printed on stdout is read once the command exits, not streamed as output.
        const documentOnStdout = resultSpec && !documentDirectory;
        const result = await runProcess(executable, rendered.arguments ?? [], {
            cwd: bundleRoot,
            env: { ...process.env, ...bundleEnvironment(bundleRoot), ...extraEnv },
            ...(signal ? { signal } : {}),
            ...(documentOnStdout ? {} : { onStdout: (text: string) => void emit({ type: "output", stream: "stdout", text }) }),
            onStderr: (text) => void emit({ type: "output", stream: "stderr", text }),
        });
        let resultDocument: ResultDocument | null | undefined;
        if (resultSpec && documentDirectory) {
            resultDocument = parseResultDocumentText(await readFile(documentPath, "utf8").catch(() => ""), resultSpec.format);
        }
        else if (resultSpec) {
            resultDocument = parseResultDocumentText(result.stdout, resultSpec.format);
            if (!resultDocument && result.stdout) {
                await emit({ type: "output", stream: "stdout", text: result.stdout });
            }
        }
        const actionResult: ActionRunResult = {
            ...result,
            startedAt,
            finishedAt: new Date().toISOString(),
            command: commandLine(display.executable, display.args),
            ...(resultDocument === undefined ? {} : { resultDocument }),
        };
        await emit({ type: "complete", result: actionResult });
        return actionResult;
    }
    finally {
        if (documentDirectory) {
            await rm(documentDirectory, { recursive: true, force: true });
        }
    }
}

/** Validates a manifest data source declaration (bundle JSON, so untyped until here). */
function dataSourceSpec(value: LooseRecord | undefined): DataSourceSpec {
    const sourcePath = value?.path;
    if (typeof sourcePath !== "string" || !sourcePath) {
        throw new Error("Missing data source path.");
    }
    const args = value?.arguments ?? [];
    const optionalArgs = value?.optionalArguments ?? [];
    const environment = value?.environment ?? {};
    const workingDirectory = value?.workingDirectory;
    if (!Array.isArray(args) || !args.every((argument) => typeof argument === "string")) {
        throw new Error(`Data source ${sourcePath} arguments must be strings.`);
    }
    if (!Array.isArray(optionalArgs) || !optionalArgs.every((group) => Array.isArray(group) && group.every((argument) => typeof argument === "string"))) {
        throw new Error(`Data source ${sourcePath} optionalArguments must be lists of strings.`);
    }
    if (environment == null || typeof environment !== "object" || !Object.values(environment).every((item) => typeof item === "string")) {
        throw new Error(`Data source ${sourcePath} environment values must be strings.`);
    }
    if (workingDirectory != null && typeof workingDirectory !== "string") {
        throw new Error(`Data source ${sourcePath} workingDirectory must be a string.`);
    }
    const timeoutSeconds = value?.timeoutSeconds;
    if (timeoutSeconds != null && !isPositiveNumber(timeoutSeconds)) {
        throw new Error(`Data source ${sourcePath} timeoutSeconds must be a positive number.`);
    }
    const transform = dataSourceTransform(value?.transform, sourcePath);
    return {
        path: sourcePath,
        arguments: args,
        optionalArguments: optionalArgs as string[][],
        environment: environment as StringMap,
        ...(workingDirectory ? { workingDirectory } : {}),
        ...(timeoutSeconds != null ? { timeoutMs: timeoutSeconds * 1000 } : {}),
        ...(transform ? { transform } : {}),
    };
}

function isPositiveNumber(value: unknown): value is number {
    return typeof value === "number" && Number.isFinite(value) && value > 0;
}

export async function runDataSource(
    dataSourceValue: LooseRecord | undefined,
    context: CommandContext,
    bundleRoot: string,
    runProcess: RunProcess,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<DataSourcePayload> {
    const { path: sourcePath, stdout, transform } = await runDataSourceScript(
        dataSourceValue, context, bundleRoot, runProcess, undefined, checkOnlineOnly,
    );
    if (transform) {
        return transformedPayload(sourcePath, stdout, transform, bundleRoot);
    }
    try {
        return JSON.parse(stdout || "{}") as DataSourcePayload;
    }
    catch (error) {
        throw new Error(`Data source ${sourcePath} did not print valid JSON: ${errorMessage(error)}`);
    }
}

export class DataSourceProcessError extends Error {
    readonly diagnostic: DataSourceError;

    constructor(sourcePath: string, exitCode: number | null, stderr: string) {
        super(`Data source ${sourcePath} exited ${exitCode}: ${stderr || "no stderr"}`);
        // The bundle launchers check for an installed runtime before running the requested command.
        // Exit 127 alone can also mean an unrelated command is missing.
        const missingRuntime = /^(?:Error: )?(?:WGS Extract (?:bundle )?runtime is not installed at |WGS Extract CLI setup has not finished[: (]|WGS Extract's tools are missing from |Cannot activate WGS Extract's runtime: .*\. Run Setup again\.)/m.test(stderr)
            || /(?:^|: )Pixi was not found\. Run the WGS Extract setup action again\.\s*$/m.test(stderr);
        this.diagnostic = {
            code: missingRuntime ? "setup-required" : exitCode === 127 ? "command-unavailable" : "load-failed",
            details: stderr.trim() ? stderr : this.message,
        };
    }
}

/** Runs a data source's script and returns what it printed, unparsed, with the transform that maps it. */
export async function runDataSourceScript(
    dataSourceValue: LooseRecord | undefined,
    context: CommandContext,
    bundleRoot: string,
    runProcess: RunProcess,
    timeoutMs?: number,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<{ path: string; stdout: string; transform?: DataSourceTransform }> {
    const dataSource = dataSourceSpec(dataSourceValue);
    const executable = await resolvePlatformScriptPath(dataSource.path, bundleRoot);
    const workingDirectory = dataSource.workingDirectory ? resolveBundlePath(dataSource.workingDirectory, bundleRoot) : bundleRoot;
    const resolvedContext = await contextWithFileState(context, bundleRoot, checkOnlineOnly);
    // Each optional group is left out when a placeholder in it is empty, as in an action's command.
    const args = renderedCommand({ executable: dataSource.path, arguments: dataSource.arguments, optionalArguments: dataSource.optionalArguments }, resolvedContext).arguments ?? [];
    const env: Record<string, string | undefined> = {
        ...process.env,
        ...bundleEnvironment(bundleRoot),
        WGSEXTRACT_GUI_DATA_SOURCE: "1",
    };
    for (const [key, value] of Object.entries(context.fieldValues ?? {})) {
        env[`WGSEXTRACT_GUI_FIELD_${environmentKey(key)}`] = value === undefined ? undefined : String(value);
    }
    for (const [key, value] of Object.entries(context.configValues ?? {})) {
        env[`WGSEXTRACT_GUI_CONFIG_${environmentKey(key)}`] = value === undefined ? undefined : String(value);
    }
    for (const [key, value] of Object.entries(dataSource.environment)) {
        env[key] = interpolate(value, resolvedContext);
    }
    const result = await runProcess(executable, args, { cwd: workingDirectory, env, timeoutMs: timeoutMs ?? dataSource.timeoutMs ?? defaultDataSourceTimeoutMs() });
    if (result.exitCode !== 0) {
        throw new DataSourceProcessError(dataSource.path, result.exitCode, result.stderr);
    }
    return { path: dataSource.path, stdout: result.stdout, ...(dataSource.transform ? { transform: dataSource.transform } : {}) };
}
export async function contextWithFileState(
    context: CommandContext,
    bundleRoot: string,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<CommandContext> {
    return { ...context, fileStateValues: await fileStateValues(context, bundleRoot, checkOnlineOnly) };
}
export async function fileStateValues(
    context: CommandContext,
    bundleRoot: string,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<StringMap> {
    const values: StringMap = {};
    const sourceValues: ValueMap = {
        ...(context.fieldValues ?? {}),
        ...(context.configValues ?? {}),
        ...(context.rowValues ?? {}),
    };
    for (const [id, rawPath] of Object.entries(sourceValues)) {
        Object.assign(values, await fileStateForPath(id, rawPath, bundleRoot, checkOnlineOnly));
    }
    return values;
}
async function fileStateForPath(
    id: string,
    rawPath: unknown,
    bundleRoot: string,
    checkOnlineOnly?: CloudOfflineChecker,
): Promise<StringMap> {
    const pathText = firstPathValue(rawPath);
    const values: StringMap = {
        [`${id}.pathExtension`]: "",
        [`${id}.isIndexed`]: "false",
        [`${id}.isSorted`]: "false",
        [`${id}.isUnaligned`]: "false",
        [`${id}.isGvcf`]: "false",
        [`${id}.isBgzf`]: "false",
        [`${id}.exists`]: "false",
        [`${id}.fileSize`]: "",
        [`${id}.fileSizeGB`]: "",
        [`${id}.parentDir`]: "",
    };
    if (!pathText) {
        return values;
    }
    const resolvedPath = resolveUserPath(pathText, bundleRoot);
    values[`${id}.pathExtension`] = path.extname(resolvedPath).replace(/^\./, "").toLowerCase();
    values[`${id}.parentDir`] = path.dirname(resolvedPath);
    try {
        const info = await stat(resolvedPath);
        values[`${id}.exists`] = "true";
        if (info.isFile()) {
            values[`${id}.fileSize`] = String(info.size);
            values[`${id}.fileSizeGB`] = (Number(info.size) / 1_073_741_824).toFixed(2);
            const variantKind = variantFileKind(resolvedPath);
            const variantFile = variantKind !== null;
            values[`${id}.isIndexed`] = String(
                variantFile ? await isIndexedVariantFile(resolvedPath) : await isIndexedAlignment(resolvedPath),
            );
            const readsAlignment = isAlignmentHeaderFile(resolvedPath);
            if (variantKind !== null || readsAlignment) {
                try {
                    const { handle } = await openNoRecallRead(resolvedPath, { checkOnlineOnly });
                    try {
                        if (variantKind !== null) {
                            const state = await variantStateFromHandle(handle, variantKind);
                            values[`${id}.isGvcf`] = String(state.isGvcf);
                            values[`${id}.isBgzf`] = String(state.isBgzf);
                        }
                        if (readsAlignment) {
                            const header = await alignmentHeaderFromHandle(handle);
                            values[`${id}.isSorted`] = String(header.sorted);
                            values[`${id}.isUnaligned`] = String(header.unaligned);
                        }
                    } finally {
                        await handle.close();
                    }
                } catch (error) {
                    const code = errnoCode(error);
                    if (
                        !(error instanceof OnlineOnlyFileError) &&
                        !isDatalessReadRefused(error) &&
                        code !== "ENOENT" &&
                        code !== "ENOTDIR" &&
                        code !== "EACCES" &&
                        code !== "EPERM" &&
                        code !== "ELOOP"
                    ) {
                        throw error;
                    }
                }
            }
        }
    }
    catch (error) {
        if (errnoCode(error) !== "ENOENT" && errnoCode(error) !== "ENOTDIR") {
            throw error;
        }
    }
    return values;
}
export async function evaluatePrecheck(
    precheck: LooseRecord | undefined,
    context: CommandContext,
    labels: Labels,
    bundleRoot: string,
    runProcess: RunProcess,
): Promise<PrecheckEvaluation | null> {
    if (!precheck?.diskSpaceGB) {
        return null;
    }
    const interpolated = await interpolatePrecheck(precheck.diskSpaceGB, context, bundleRoot);
    const requiredGB = evaluateNumeric(interpolated);
    if (!Number.isFinite(requiredGB) || requiredGB <= 0) {
        return null;
    }
    const pathExpression = precheck.diskSpacePath || "{{out_dir}}";
    let targetPath = (await interpolatePrecheck(pathExpression, context, bundleRoot)).trim();
    if (!targetPath) {
        targetPath = context.bundleRootPath || homedir();
    }
    const expandedPath = resolveUserPath(targetPath, bundleRoot);
    const availableGB = await volumeAvailableGB(expandedPath, bundleRoot);
    if (!Number.isFinite(availableGB)) {
        return null;
    }
    const severity: PrecheckEvaluation["severity"] = availableGB < requiredGB ? "warning" : "info";
    const required = formatGB(requiredGB);
    const available = formatGB(availableGB);
    const pathLabel = await diskPathLabel(expandedPath, bundleRoot, runProcess);
    const title = severity === "warning"
        ? labels.actionPrecheckDiskSpaceTitle || "Not enough free disk space"
        : labels.actionPrecheckDiskSpaceInfoTitle || "Disk space estimate";
    const format = severity === "warning" && precheck.warningMessage
        ? await interpolatePrecheck(precheck.warningMessage, context, bundleRoot)
        : severity === "warning"
            ? labels.actionPrecheckDiskSpaceMessageFormat ||
                "Need %{required} GB free at %{path}, only %{available} GB available."
            : labels.actionPrecheckDiskSpaceInfoFormat ||
                "Estimated %{required} GB needed at %{path} (%{available} GB free).";
    return {
        severity,
        title,
        message: String(format)
            .replaceAll("%{required}", required)
            .replaceAll("%{available}", available)
            .replaceAll("%{path}", pathLabel),
        requiredGB,
        availableGB,
        path: expandedPath,
        pathLabel,
    };
}
export function setupInstallSizePrecheck(manifest: Pick<BundleManifest, "setup">): LooseRecord | null {
    const requiredGB = Number(manifest?.setup?.initialInstallSizeGB);
    if (!Number.isFinite(requiredGB) || requiredGB <= 0) {
        return null;
    }
    return {
        diskSpaceGB: String(requiredGB),
        diskSpacePath: "{{bundleRoot}}",
    };
}
export async function evaluateSetupInstallSizePrecheck(manifest: Pick<BundleManifest, "setup">, labels: Labels, bundleRoot: string, runProcess: RunProcess): Promise<PrecheckEvaluation | null> {
    const precheck = setupInstallSizePrecheck(manifest);
    if (!precheck) {
        return null;
    }
    return evaluatePrecheck(
        precheck,
        { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: bundleRoot },
        labels,
        bundleRoot,
        runProcess,
    );
}
async function interpolatePrecheck(value: unknown, context: CommandContext, bundleRoot: string): Promise<string> {
    let output = "";
    let cursor = 0;
    for (const match of String(value ?? "").matchAll(/\{\{([^}]+)\}\}/g)) {
        const placeholder = match[1];
        if (placeholder == null || match.index == null) {
            continue;
        }
        output += String(value).slice(cursor, match.index);
        output += (await precheckContextValue(context, placeholder.trim(), bundleRoot)) ?? "";
        cursor = match.index + match[0].length;
    }
    output += String(value ?? "").slice(cursor);
    return output;
}
async function precheckContextValue(context: CommandContext, placeholder: string, bundleRoot: string): Promise<string> {
    const separator = placeholder.lastIndexOf(".");
    if (separator > 0 && separator < placeholder.length - 1) {
        const fieldID = placeholder.slice(0, separator);
        const property = placeholder.slice(separator + 1);
        const rawPath = firstPathValue(context.fieldValues?.[fieldID] ?? context.configValues?.[fieldID]);
        if (property === "fileSizeGB" || property === "fileSize") {
            const bytes = await fileSizeBytes(rawPath, bundleRoot);
            if (!Number.isFinite(bytes)) {
                return "";
            }
            return property === "fileSizeGB" ? String(bytes / 1_073_741_824) : String(bytes);
        }
        if (property === "parentDir") {
            return rawPath ? path.dirname(resolveUserPath(rawPath, bundleRoot)) : "";
        }
    }
    return interpolate(`{{${placeholder}}}`, context);
}
async function fileSizeBytes(rawPath: unknown, bundleRoot: string): Promise<number> {
    if (!rawPath) {
        return Number.NaN;
    }
    try {
        const info = await stat(resolveUserPath(rawPath, bundleRoot));
        return info.isFile() ? info.size : Number.NaN;
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT") {
            return Number.NaN;
        }
        throw error;
    }
}
async function volumeAvailableGB(rawPath: string, bundleRoot: string): Promise<number> {
    let probe = resolveUserPath(rawPath, bundleRoot);
    while (probe && probe !== path.dirname(probe)) {
        try {
            const info = await statfs(probe);
            return Number(info.bavail * info.bsize) / 1_073_741_824;
        }
        catch (error) {
            if (errnoCode(error) !== "ENOENT" && errnoCode(error) !== "ENOTDIR") {
                throw error;
            }
            probe = path.dirname(probe);
        }
    }
    return Number.NaN;
}
async function diskPathLabel(rawPath: string, bundleRoot: string, runProcess: RunProcess): Promise<string> {
    const expanded = resolveUserPath(rawPath, bundleRoot);
    const folderName = path.basename(expanded) || expanded;
    const volumeName = await volumeNameForPath(expanded, bundleRoot, runProcess);
    return volumeName && volumeName !== folderName ? `${folderName} (${volumeName})` : folderName;
}
export async function volumeNameForPath(rawPath: string, bundleRoot: string, runProcess: RunProcess): Promise<string | undefined> {
    const probe = await existingAncestor(rawPath, bundleRoot);
    if (platform() === "win32") {
        const root = path.parse(probe).root;
        return root ? root.replace(/[\\/]$/, "") : undefined;
    }
    if (platform() === "darwin") {
        try {
            const result = await runProcess("/usr/sbin/diskutil", ["info", "-plist", probe], {
                cwd: bundleRoot,
                env: process.env,
                maxOutputBytes: 262_144,
                maxErrorBytes: 16_384,
            });
            if (result.exitCode === 0) {
                const match = /<key>VolumeName<\/key>\s*<string>([^<]+)<\/string>/.exec(result.stdout);
                if (match?.[1]) {
                    return decodeXML(match[1]);
                }
            }
        }
        catch (error) {
            if (errorMessage(error) !== "Process cancelled.") {
                console.warn(`Could not read volume name for ${probe}: ${errorMessage(error)}`);
            }
            return undefined;
        }
    }
    return undefined;
}
async function existingAncestor(rawPath: string, bundleRoot: string): Promise<string> {
    let probe = resolveUserPath(rawPath, bundleRoot);
    while (probe && probe !== path.dirname(probe)) {
        try {
            await stat(probe);
            return probe;
        }
        catch (error) {
            if (errnoCode(error) !== "ENOENT" && errnoCode(error) !== "ENOTDIR") {
                throw error;
            }
            probe = path.dirname(probe);
        }
    }
    return probe || resolveUserPath(rawPath, bundleRoot);
}
