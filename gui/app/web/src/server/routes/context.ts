import type { IncomingMessage, ServerResponse } from "node:http";
import type { BundleManifest, Labels, LooseRecord, RunProcess } from "../../../../shared/types.js";
import type { CloudOfflineChecker } from "../cloud-offline.js";
import type { JobServer } from "../job-server.js";
import type { DynamicActions } from "../manifest-lookup.js";
import type { EmitEvent } from "../ndjson.js";
import type { NativePickerEndpoint } from "../path-picker.js";
import type { RemoteAccessStore } from "../remote-access.js";
import type { RemoteListener } from "../remote-listener.js";
import type { LaunchExternalProcess } from "../system-browser.js";
import type { WorkspaceMoveTarget } from "../workspace-move.js";
import type { AppUI } from "../ui-preference.js";

interface LocalizedBundle {
    manifest: BundleManifest;
    labels?: Labels;
    [key: string]: unknown;
}

export interface RequestHandlerContext {
    uiOverride?: AppUI;
    addDevReloadClient: (response: ServerResponse) => void;
    openBrowser?: (url: URL) => Promise<void>;
    launchExternalProcess?: LaunchExternalProcess;
    apiToken: string;
    /** True when a launcher (Tauri/Electron) injects the token into its own webview instead of index.html. */
    apiTokenInjectedByLauncher?: boolean;
    appVersion?: string;
    /** A development run: its version is the latest release's, and it always counts as out of date. */
    appVersionDev?: boolean;
    bundleRoot: string;
    defaultLocale?: string;
    distRoot: string;
    /** Actions most recently returned by control data sources, which replace the control's declared row actions. */
    dynamicActions: DynamicActions;
    enableDevReload: boolean;
    devReloadId?: string;
    hostnames?: string[];
    /** Optional override for the cloud-offline metadata probe. */
    isOnlineOnlyPath?: CloudOfflineChecker;
    /** The bundle's job server, when its manifest declares one. */
    jobServer: JobServer | undefined;
    localizedBundleLoader: {
        load: (locale?: string, preferredLocales?: string[]) => Promise<LocalizedBundle>;
        /** The startup preload, which holds a workspace use while it bootstraps the settings files. */
        preloaded?: Promise<unknown> | undefined;
    };
    loadBundle: (requestedSource: string) => Promise<LooseRecord>;
    /** Moves the users workspace, or one setting's folder, and loads the bundle again. */
    moveWorkspace: (target: WorkspaceMoveTarget, emit: EmitEvent, signal: AbortSignal) => Promise<string | void>;
    /** The workspace manifest; actions, data sources, and settings files are only ever resolved from it. */
    manifest: BundleManifest;
    maxBodyBytes: number;
    nativePicker?: NativePickerEndpoint | undefined;
    /** Optional override for the macOS picker availability probe, only for local desktop requests. */
    macPickerAvailable?: boolean;
    /** Backend-only credential storage override for embedding hosts and tests. */
    remoteViewerConfigFile?: string;
    /** Optional remote-access session store override for tests. */
    remoteAccessStore?: RemoteAccessStore;
    /** Optional password hash/verify overrides for deterministic concurrency tests. */
    remoteAccessCrypto?: {
        hashPassword?: (password: string) => Promise<string>;
        verifyPassword?: (password: string, storedHash: string) => Promise<boolean>;
    };
    /** Optional dedicated all-interfaces listener managed when remote access is enabled. */
    remoteListener?: RemoteListener;
    /** True when the primary server was explicitly launched on a wildcard interface (0.0.0.0 or ::). */
    wildcardHost?: boolean;
    repoRoot: string;
    runProcess: RunProcess;
    shutdown: (reason: string) => void;
    sourceBundleRoot: string;
    setupContextChanging?: boolean;
    setupRevision?: number;
    bundleGeneration?: number;
    webRoot: string;
    workspaceMoveRevision?: string;
}

export type RequestRoute = (request: IncomingMessage, response: ServerResponse) => Promise<void>;
export type PostRoutes = Record<string, RequestRoute>;
