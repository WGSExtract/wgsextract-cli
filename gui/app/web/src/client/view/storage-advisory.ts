import { looksCloudSynced } from "../../../../shared/storage-paths.js";
import { isSameOrInsidePath, resolveWorkspaceDisplayPath } from "../../../../shared/workspace-paths.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { workspaceRoots } from "../model.js";
import { state } from "../state.js";

const scratchAndReferenceSettings = new Set(["temp_directory", "reference_library", "reference_genome_library"]);
/** With no setting key, the advice is for moving the whole users workspace. */
export function renderStorageAdvisory(setting: string | undefined, value: unknown, id?: string): string {
    if (typeof value !== "string" || (setting !== undefined && !scratchAndReferenceSettings.has(setting) && setting !== "output_directory")) {
        return "";
    }
    const resolved = resolveWorkspaceDisplayPath(value.trim(), workspaceRoots());
    const aliases = state.cloudStorageAliases;
    const absolute = aliases && /^~(?:[\\/]|$)/.test(resolved) ? aliases.home + resolved.slice(1) : resolved;
    if (!looksCloudSynced(absolute) && !aliases?.folders.some((root) => isSameOrInsidePath(root, absolute))) {
        return "";
    }
    const note = setting === "output_directory" ? state.labels.cloudOutputAdvice : state.labels.cloudWorkloadAdvice;
    return `<span class="field-note" role="status" data-storage-advisory${id ? ` id="${escapeAttribute(id)}"` : ""}>${escapeHTML(note)}</span>`;
}
