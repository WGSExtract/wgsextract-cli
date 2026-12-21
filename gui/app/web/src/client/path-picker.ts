import type { PathPickResponse } from "../../../shared/types.js";
import { ensureFolderAllowed } from "./allowed-folders.js";
import { api } from "./api.js";
import { bundlePickerFile, openBrowserPathPicker } from "./browser-path-picker.js";
import { desktopText } from "./desktop-text.js";
import { errorMessage } from "./model.js";
import { captureBundleToken, isBundleSwitching, isBundleTokenCurrent } from "./operations-state.js";
import { pathPickerDefaultPath, type PathPickerSpec } from "./path-picker-defaults.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";

export async function chooseLocalPath(spec: PathPickerSpec, currentValue: unknown) {
    const kind = pathPickerKind(spec);
    const isBundlePicker = kind === "bundle";
    const bundle = captureBundleToken();
    const canProceed = () => (isBundlePicker ? !isBundleSwitching() : isBundleTokenCurrent(bundle));
    if (!canProceed()) {
        return null;
    }
    try {
        const result = await requestPickedPath({
            kind,
            title: pathPickerTitle(spec),
            defaultPath: pathPickerDefaultPath(spec, currentValue, state),
            ...(spec?.multiple ? { multiple: true } : {}),
        }, isBundlePicker ? null : bundle.bundleGeneration, canProceed);
        if (!canProceed() || !result || result.cancelled) {
            return null;
        }
        if (Array.isArray(result.paths) && result.paths.length > 0) {
            return result.paths.join("\n");
        }
        return result.path ?? null;
    }
    catch (error) {
        if (canProceed()) {
            appendTerminal("error", pathPickerTitle(spec), errorMessage(error));
            scheduleRender();
        }
        return null;
    }
}

export async function requestPickedPath(
    body: { kind: string; title: string; defaultPath: string; multiple?: boolean },
    bundleGeneration: number | null,
    canProceed: () => boolean,
) {
    const request = (data: object) => api<PathPickResponse>("/api/path/pick", { body: data, bundleGeneration });
    const result = await request(body);
    if (!canProceed()) return result;
    if (!result.picker) {
        if (body.kind === "directory" && !result.cancelled && result.path) {
            await ensureFolderAllowed(result.path, result.canonicalPath);
        }
        return result;
    }
    const selection = await openBrowserPathPicker(result.picker, {
        title: body.title,
        text: desktopText,
        browse: (url, signal) => api(url, { signal }),
        directory: body.kind === "directory",
        defaultPath: body.defaultPath,
        ...(body.multiple ? { multiple: true } : {}),
        ...(body.kind === "bundle" ? { matchesFile: bundlePickerFile } : {}),
    });
    if (!selection || !canProceed()) return undefined;
    const isDirectFolderPath = body.kind === "directory" && typeof selection === "string";
    const picked = await request({
        ...body,
        ...(isDirectFolderPath ? { newRoot: true } : {}),
        selection,
    });
    if (body.kind === "directory" && picked && !picked.cancelled && picked.path) {
        await ensureFolderAllowed(picked.path, picked.canonicalPath);
    }
    return picked;
}

function pathPickerTitle(spec: PathPickerSpec) {
    return spec?.label ? desktopText("desktop.picker.named", { label: spec.label })
        : desktopText(pathPickerKind(spec) === "directory" ? "desktop.picker.directory"
            : spec?.multiple ? "desktop.picker.files" : "desktop.picker.file");
}
function pathPickerKind(spec: PathPickerSpec) {
    const explicitKind = String(spec?.pathType ?? spec?.pathKind ?? spec?.pathMode ?? "").toLowerCase();
    if (explicitKind === "directory" || explicitKind === "folder") {
        return "directory";
    }
    if (explicitKind === "file" || explicitKind === "bundle") {
        return explicitKind;
    }
    const id = String(spec?.id ?? "").toLowerCase();
    const key = String(spec?.key ?? "").toLowerCase();
    const label = String(spec?.label ?? "").toLowerCase();
    const tooltip = String(spec?.tooltip ?? "").toLowerCase();
    const searchable = `${id} ${key} ${label} ${tooltip}`;
    if (id === "ref_path" || key === "reference_library") {
        return "directory";
    }
    if (/(^|[_\s-])(out|output)[_\s-]*(dir|directory)($|[_\s-])/.test(searchable) ||
        /(^|[_\s-])(dir|directory|folder|library|cache)($|[_\s-])/.test(searchable)) {
        return "directory";
    }
    return "file";
}
