import { looksCloudSynced } from "../../../../shared/storage-paths.js";
import { isSameOrInsidePath, resolveWorkspaceDisplayPath } from "../../../../shared/workspace-paths.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { workspaceRoots } from "../model.js";
import { state } from "../state.js";

const scratchAndReferenceSettings = new Set(["temp_directory", "reference_library", "reference_genome_library"]);
export function renderStorageAdvisory(setting: string, value: unknown, id?: string): string {
    if (typeof value !== "string" || (!scratchAndReferenceSettings.has(setting) && setting !== "output_directory")) {
        return "";
    }
    const resolved = resolveWorkspaceDisplayPath(value.trim(), workspaceRoots());
    if (!looksCloudSynced(resolved) && !state.cloudStorageAliases.some((root) => isSameOrInsidePath(root, resolved))) {
        return "";
    }
    const note = setting === "output_directory" ? state.labels.cloudOutputAdvice : state.labels.cloudWorkloadAdvice;
    return `<span class="field-note" role="status" data-storage-advisory${id ? ` id="${escapeAttribute(id)}"` : ""}>${escapeHTML(note)}</span>`;
}
