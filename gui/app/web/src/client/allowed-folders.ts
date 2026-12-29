import { useTypesPolicy, type PolicyUseType } from "../../../shared/policy.js";
import type { BrowsePickerListing, PathPickResponse } from "../../../shared/types.js";
import { api } from "./api.js";
import { openBrowserPathPicker } from "./browser-path-picker.js";
import { desktopText } from "./desktop-text.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";

type NextSettingsSnapshot = {
    path?: string;
    target?: string;
    workspace?: string;
    workspaceRevision?: string;
    values?: Record<string, string>;
    allowedRoots?: string[];
    allowedRootLabels?: string[];
    allowedRootsAccessOnly?: boolean;
    rootsRestartRequired?: boolean;
};

function parseUseType(raw: unknown): PolicyUseType {
    const policy = useTypesPolicy();
    if (typeof raw === "string" && (policy.ordered_use_types as readonly string[]).includes(raw)) {
        return raw as PolicyUseType;
    }
    return policy.default_use_type;
}

type AllowedRootsResponse = {
    allowedRoots?: string[];
    allowedRootLabels?: string[];
    allowedRootsAccessOnly?: boolean;
    rootsRestartRequired?: boolean;
    rootsRestartFailed?: boolean;
};

export type AllowedFoldersState = {
    loaded: boolean;
    loading: boolean;
    busy: boolean;
    error: string;
    path: string;
    target: string;
    workspace: string;
    allowedRoots: string[];
    allowedRootLabels: string[];
    rootsRestartRequired: boolean;
    useType: PolicyUseType;
    useTypeSaving: boolean;
    useTypeError: string;
};

const foldersState: AllowedFoldersState = {
    loaded: false,
    loading: false,
    busy: false,
    error: "",
    path: "",
    target: "",
    workspace: "",
    allowedRoots: [],
    allowedRootLabels: [],
    rootsRestartRequired: false,
    useType: useTypesPolicy().default_use_type,
    useTypeSaving: false,
    useTypeError: "",
};

export function allowedFoldersState(): Readonly<AllowedFoldersState> {
    return foldersState;
}

export function ensureAllowedFoldersLoaded(): void {
    if (foldersState.loaded || foldersState.loading) return;
    foldersState.loading = true;
    void api<NextSettingsSnapshot>("/api/next/settings", { body: {} })
        .then((snapshot) => {
            foldersState.path = snapshot.path ?? "";
            foldersState.target = snapshot.target ?? "";
            foldersState.workspace = snapshot.workspace ?? "";
            foldersState.allowedRoots = snapshot.allowedRoots ?? [];
            foldersState.allowedRootLabels = snapshot.allowedRootLabels ?? [];
            foldersState.rootsRestartRequired = Boolean(snapshot.rootsRestartRequired);
            foldersState.useType = parseUseType(snapshot.values?.use_type);
            foldersState.useTypeError = "";
            foldersState.error = "";
            foldersState.loaded = true;
            if (!snapshot.allowedRootsAccessOnly && snapshot.path && snapshot.target) {
                void api<AllowedRootsResponse>("/api/next/settings/allowed-roots", {
                    body: {
                        action: "set_access_only",
                        accessOnly: true,
                        path: snapshot.path,
                        target: snapshot.target,
                    },
                }).catch(() => {});
            }
        })
        .catch((err: unknown) => {
            foldersState.error =
                err instanceof Error && err.message
                    ? `${desktopText("desktop.allowedFolders.error")} (${err.message})`
                    : desktopText("desktop.allowedFolders.error");
        })
        .finally(() => {
            foldersState.loading = false;
            scheduleRender();
        });
}

export async function ensureFolderAllowed(folder: string, canonicalPath?: string): Promise<void> {
    const trimmed = folder.trim();
    if (!trimmed) return;
    try {
        const snapshot = await api<NextSettingsSnapshot>("/api/next/settings", { body: {} });
        foldersState.path = snapshot.path ?? "";
        foldersState.target = snapshot.target ?? "";
        foldersState.workspace = snapshot.workspace ?? "";
        foldersState.allowedRoots = snapshot.allowedRoots ?? [];
        foldersState.allowedRootLabels = snapshot.allowedRootLabels ?? [];
        foldersState.rootsRestartRequired = Boolean(snapshot.rootsRestartRequired);
        foldersState.loaded = true;
        const normalize = (p: string) => p.replace(/\\/g, "/").replace(/\/+$/, "");
        const candidate = normalize(canonicalPath?.trim() || trimmed);
        const alreadyCovered = foldersState.allowedRoots.some((root) => {
            const normRoot = normalize(root);
            return normRoot !== "" && (candidate === normRoot || candidate.startsWith(`${normRoot}/`));
        });
        if (alreadyCovered) return;
        const updated = await api<AllowedRootsResponse>("/api/next/settings/allowed-roots", {
            body: {
                action: "add",
                accessOnly: true,
                folder: trimmed,
                confirmedCanonicalPath: canonicalPath?.trim() || trimmed,
                path: foldersState.path,
                target: foldersState.target,
                expected: foldersState.allowedRoots,
            },
        });
        foldersState.allowedRoots = updated.allowedRoots ?? foldersState.allowedRoots;
        foldersState.allowedRootLabels = updated.allowedRootLabels ?? foldersState.allowedRootLabels;
        foldersState.rootsRestartRequired = Boolean(updated.rootsRestartRequired);
        foldersState.error = "";
        scheduleRender();
    } catch {
        // Non-fatal: the picker still returns the chosen folder even if settings cannot be updated.
    }
}

export async function addAllowedFolder(): Promise<void> {
    if (foldersState.busy) return;
    foldersState.busy = true;
    foldersState.error = "";
    scheduleRender();
    try {
        if (!foldersState.loaded) {
            const snapshot = await api<NextSettingsSnapshot>("/api/next/settings", { body: {} });
            foldersState.path = snapshot.path ?? "";
            foldersState.target = snapshot.target ?? "";
            foldersState.workspace = snapshot.workspace ?? "";
            foldersState.allowedRoots = snapshot.allowedRoots ?? [];
            foldersState.allowedRootLabels = snapshot.allowedRootLabels ?? [];
            foldersState.rootsRestartRequired = Boolean(snapshot.rootsRestartRequired);
            foldersState.loaded = true;
        }
        const pickBody = {
            kind: "directory" as const,
            title: desktopText("desktop.allowedFolders.add"),
            defaultPath: foldersState.workspace || undefined,
            newRoot: true,
        };
        let picked = await api<PathPickResponse>("/api/path/pick", { body: pickBody });
        if (picked?.picker) {
            const selection = await openBrowserPathPicker(picked.picker, {
                title: pickBody.title,
                text: (key) => desktopText(key),
                browse: (url, signal) => api<BrowsePickerListing>(url, { signal }),
                directory: true,
            });
            if (!selection) return;
            picked = await api<PathPickResponse>("/api/path/pick", {
                body: { ...pickBody, selection },
            });
        }
        if (!picked?.path || picked.cancelled) return;
        const confirmedCanonicalPath = picked.canonicalPath || picked.path;
        const updated = await api<AllowedRootsResponse>("/api/next/settings/allowed-roots", {
            body: {
                action: "add",
                accessOnly: true,
                folder: picked.path,
                confirmedCanonicalPath,
                path: foldersState.path,
                target: foldersState.target,
                expected: foldersState.allowedRoots,
            },
        });
        foldersState.allowedRoots = updated.allowedRoots ?? foldersState.allowedRoots;
        foldersState.allowedRootLabels = updated.allowedRootLabels ?? foldersState.allowedRootLabels;
        foldersState.rootsRestartRequired = Boolean(updated.rootsRestartRequired);
    } catch (err: unknown) {
        foldersState.error =
            err instanceof Error && err.message
                ? `${desktopText("desktop.allowedFolders.error")} (${err.message})`
                : desktopText("desktop.allowedFolders.error");
    } finally {
        foldersState.busy = false;
        scheduleRender();
    }
}

export async function removeAllowedFolder(folder: string): Promise<void> {
    if (foldersState.busy || !folder) return;
    foldersState.busy = true;
    foldersState.error = "";
    scheduleRender();
    try {
        const updated = await api<AllowedRootsResponse>("/api/next/settings/allowed-roots", {
            body: {
                action: "remove",
                folder,
                path: foldersState.path,
                target: foldersState.target,
                expected: foldersState.allowedRoots,
            },
        });
        foldersState.allowedRoots = updated.allowedRoots ?? foldersState.allowedRoots;
        foldersState.allowedRootLabels = updated.allowedRootLabels ?? foldersState.allowedRootLabels;
        foldersState.rootsRestartRequired = Boolean(updated.rootsRestartRequired);
    } catch (err: unknown) {
        foldersState.error =
            err instanceof Error && err.message
                ? `${desktopText("desktop.allowedFolders.error")} (${err.message})`
                : desktopText("desktop.allowedFolders.error");
    } finally {
        foldersState.busy = false;
        scheduleRender();
    }
}

export async function applyAllowedFolders(): Promise<void> {
    if (foldersState.busy) return;
    foldersState.busy = true;
    foldersState.error = "";
    scheduleRender();
    try {
        const updated = await api<AllowedRootsResponse>("/api/next/settings/allowed-roots", {
            body: {
                action: "apply",
                path: foldersState.path,
                target: foldersState.target,
            },
        });
        foldersState.allowedRoots = updated.allowedRoots ?? foldersState.allowedRoots;
        foldersState.allowedRootLabels = updated.allowedRootLabels ?? foldersState.allowedRootLabels;
        foldersState.rootsRestartRequired = Boolean(updated.rootsRestartRequired);
    } catch (err: unknown) {
        foldersState.error =
            err instanceof Error && err.message
                ? `${desktopText("desktop.allowedFolders.error")} (${err.message})`
                : desktopText("desktop.allowedFolders.error");
    } finally {
        foldersState.busy = false;
        scheduleRender();
    }
}

export async function saveIntendedUse(raw: string): Promise<void> {
    const policy = useTypesPolicy();
    if (!(policy.ordered_use_types as readonly string[]).includes(raw)) return;
    const next = raw as PolicyUseType;
    if (foldersState.useTypeSaving) return;
    const previous = foldersState.useType;
    foldersState.useTypeSaving = true;
    foldersState.useType = next;
    foldersState.useTypeError = "";
    scheduleRender();
    try {
        if (!foldersState.loaded || !foldersState.path || !foldersState.target) {
            const snapshot = await api<NextSettingsSnapshot>("/api/next/settings", { body: {} });
            foldersState.path = snapshot.path ?? "";
            foldersState.target = snapshot.target ?? "";
            foldersState.workspace = snapshot.workspace ?? "";
            foldersState.allowedRoots = snapshot.allowedRoots ?? [];
            foldersState.allowedRootLabels = snapshot.allowedRootLabels ?? [];
            foldersState.rootsRestartRequired = Boolean(snapshot.rootsRestartRequired);
            foldersState.loaded = true;
        }
        const saved = await api<{ values?: Record<string, string> }>("/api/next/settings/save", {
            body: {
                path: foldersState.path,
                target: foldersState.target,
                values: { use_type: next },
            },
        });
        foldersState.useType = parseUseType(saved.values?.use_type ?? next);
    } catch (err: unknown) {
        foldersState.useType = previous;
        const baseError = state.labels.useTypeSaveError ?? "Couldn’t save your intended use. Try again.";
        foldersState.useTypeError = err instanceof Error && err.message ? `${baseError} (${err.message})` : baseError;
    } finally {
        foldersState.useTypeSaving = false;
        scheduleRender();
    }
}
