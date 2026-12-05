import path from "node:path";
import { HttpError } from "../errors.js";
import { localDiagnosticJSON } from "../next-local-diagnostics.js";
import { computeStorageSummary, resolveMovableFolders } from "../storage-usage.js";
import { usersWorkspaceFor } from "../users-workspace.js";
import { requireViewerLoopback } from "../viewer-files.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute } from "./json.js";

// Keep the filesystem and cloud-name policy in the CLI's cross-platform classifier.
const classifyPaths = `
import json, sys
from wgsextract_cli.core.storage_placement import StorageInspector
inspector = StorageInspector()
print(json.dumps([inspector.classify(path) for path in sys.argv[1:]]))
`;

export function nextStorageRoutes(context: RequestHandlerContext): PostRoutes {
    return {
        "/api/next/settings/storage": jsonRoute(context, async (body, request) => {
            requireViewerLoopback(request);
            const { manifest, bundleRoot } = context;
            if (manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
            if (body.usage === true) {
                const summary = await computeStorageSummary(manifest, bundleRoot);
                return { bytes: { workspace: summary.workspace.bytes,
                    ...Object.fromEntries(Object.entries(summary.folders).map(([key, folder]) => [key, folder.bytes])) } };
            }
            const candidate = body.candidate;
            let entries: [string, string][];
            if (candidate !== undefined) {
                if (typeof candidate !== "string" || !path.isAbsolute(candidate) || candidate.includes("\0")) {
                    throw new HttpError(400, "Invalid storage path.");
                }
                entries = [["candidate", candidate]];
            } else {
                const folders = await resolveMovableFolders(manifest, bundleRoot);
                entries = [["workspace", usersWorkspaceFor(bundleRoot)], ...Object.entries(folders)];
            }
            const classification = await localDiagnosticJSON(
                context, "run-wgsextract-env.sh", ["python", "-c", classifyPaths, ...entries.map(([, folder]) => folder)],
            );
            if (!Array.isArray(classification) || classification.length !== entries.length ||
                classification.some((kind) => kind !== null && kind !== "cloud" && kind !== "network")) {
                throw new HttpError(503, "localDiagnosticUnavailable");
            }
            return { placement: Object.fromEntries(entries.map(([key], index) => [key, classification[index]])) };
        }),
    };
}
