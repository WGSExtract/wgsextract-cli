import { stat } from "node:fs/promises";
import type { IncomingMessage } from "node:http";
import path from "node:path";
import { HttpError } from "../errors.js";
import { hasUnsafeLocalPathComponents, resolveNextLocalPath } from "../next-local-path.js";
import type { PathPickerKind } from "../path-picker.js";
import { isLocalDesktopRequest } from "../request-guard.js";
import { localAbsolute } from "./next-job-results.js";
import type { RequestHandlerContext } from "./context.js";
import { resolveBrowseSelection } from "./tool-bridge.js";

export function browserPathOptions(context: RequestHandlerContext, request: IncomingMessage, newRoot = false) {
    const localDesktop = isLocalDesktopRequest(request);
    return {
        nativePicker: localDesktop ? context.nativePicker : undefined,
        localDesktop,
        macPickerAvailable: context.macPickerAvailable,
        manualOnly: newRoot || !context.jobServer || context.manifest.id !== "wgs-extract",
    };
}

export async function selectedBrowsePath(context: RequestHandlerContext, selection: unknown, kind: PathPickerKind) {
    const server = context.jobServer;
    const address = await server?.address().catch(() => undefined);
    if (!address || context.manifest.id !== "wgs-extract" || context.jobServer !== server || context.setupContextChanging) {
        throw new HttpError(503, "Job server unavailable.");
    }
    const selected = await resolveBrowseSelection(address, selection, kind === "directory" ? kind : "file", AbortSignal.timeout(15_000));
    if (context.jobServer !== server || context.setupContextChanging || server?.activeAddress() !== address) {
        throw new HttpError(409, "The job server changed. Refresh and try again.");
    }
    return selected;
}

/** No directory listing in bundles without a job server, or when adding a new explicit root. */
export async function typedPickerPath(value: string, kind: PathPickerKind) {
    if (hasUnsafeLocalPathComponents(value)) throw new HttpError(400, "Enter an absolute local path.");
    const selected = resolveNextLocalPath(value);
    if (!localAbsolute(selected)) {
        throw new HttpError(400, "Enter an absolute local path.");
    }
    const info = await stat(selected).catch(() => undefined);
    if (!(kind === "directory" ? info?.isDirectory() : info?.isFile())) {
        throw new HttpError(400, "The typed path does not match the requested file or folder.");
    }
    return path.normalize(selected);
}
